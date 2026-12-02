"""Head of Department pages: doctor accounts, their locations and counters.

Services are managed on the shared pages in admin_view.
Only doctor accounts are reachable here; any other account is a 404.
"""
from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import DOCTOR_ROLES, Branch, Counter, ServiceType, User, UserRole
from app.services import user_service
from app.services.audit_service import AuditService
from app.services.queue_service import QueueService
from app.services.user_service import UserInputError
from app.utils.decorators import audit_action, require_role
from app.views import hod_view_bp

# Includes the legacy doctor role so that those accounts can be moved to a
# current one.
_MANAGED_ROLES = (*DOCTOR_ROLES, UserRole.SPECIALIST_DOCTOR)


def _doctor_or_404(user_id):
    user = db.get_or_404(User, user_id)
    if user.role not in _MANAGED_ROLES:
        abort(404)
    return user


def _check_not_seeing_patient(user):
    """Moving or deactivating would leave the called patient unfinishable."""
    token = QueueService.open_token_for(user)
    if token:
        raise UserInputError(
            f"{user.full_name} is still seeing token {token.token_number}. "
            "Finish it before changing their location or deactivating them.")


def _counter_of(user):
    """The counter or room the staff console uses for this doctor."""
    return Counter.query.filter_by(
        user_id=user.id, branch_id=user.branch_id, is_active=True,
    ).order_by(Counter.id).first()


def _counters_labelled(branch_id, label):
    return Counter.query.filter(
        Counter.branch_id == branch_id,
        func.lower(Counter.label) == label.lower(),
    ).order_by(Counter.id).all()


def _read_counter(doctor, branch_id):
    """The submitted counter label, free to give to this doctor ("" for none)."""
    label = " ".join(request.form.get("counter", "").split())
    if len(label) > Counter.label.type.length:
        raise UserInputError(
            f"Counter must be {Counter.label.type.length} characters or fewer.")
    for counter in _counters_labelled(branch_id, label) if label else []:
        holder = counter.officer
        if counter.is_active and holder and holder.is_active \
                and not (doctor and holder.id == doctor.id):
            raise UserInputError(
                f"{counter.label} is already assigned to {holder.full_name}.")
    return label


def _assign_counter(doctor, label):
    """Make `label` the doctor's only counter, creating it if it is new.

    Counters are released rather than deleted: past tokens refer to them.
    """
    counter = None
    if label:
        matches = _counters_labelled(doctor.branch_id, label)
        counter = next(
            (c for c in matches if c.user_id == doctor.id and c.is_active),
            matches[0] if matches else None)
    for held in Counter.query.filter_by(user_id=doctor.id).all():
        if held is not counter:
            held.user_id = None
    if label:
        if counter is None:
            counter = Counter(branch_id=doctor.branch_id, label=label)
            db.session.add(counter)
        counter.user_id = doctor.id
        counter.is_active = True


def _form_page(doctor):
    # Active locations only, plus the one the doctor is already at.
    branches = [
        branch for branch in Branch.query.order_by(Branch.name).all()
        if branch.is_active or (doctor and branch.id == doctor.branch_id)
    ]
    selected = set()
    counter = _counter_of(doctor) if doctor else None
    if doctor:
        codes = set(doctor.allowed_service_codes)
        selected = {service.id for service in ServiceType.query.filter(
            ServiceType.code.in_(codes)).all()}
    return render_template(
        "hod/doctor_form.html", doctor=doctor, branches=branches,
        roles=user_service.role_choices(DOCTOR_ROLES),
        counter_label=counter.label if counter else "",
        counter_max=Counter.label.type.length,
        services=ServiceType.query.filter_by(is_active=True)
        .order_by(ServiceType.name).all(),
        selected_service_ids=selected,
    )


def _read_form(doctor):
    """Validated account fields from the submitted form."""
    form = request.form
    employee_id = form.get("employee_id", "").strip()
    full_name = form.get("full_name", "").strip()
    email = form.get("email", "").strip().lower()
    password = form.get("password", "")
    if not (employee_id and full_name and email and (password or doctor)):
        raise UserInputError("Employee ID, name, email and password are required.")
    user_service.check_profile(employee_id, full_name, email)
    user_service.check_unique(email, employee_id,
                              exclude_id=doctor.id if doctor else None)
    if password:
        user_service.check_password(password)
    role, specialty = user_service.resolve_role_choice(form.get("role"), DOCTOR_ROLES)
    branch_id = user_service.resolve_branch_id(form.get("branch_id"), role)
    if not (doctor and branch_id == doctor.branch_id) \
            and not db.session.get(Branch, branch_id).is_active:
        raise UserInputError("Select an active hospital location.")
    services = user_service.resolve_services(
        form.getlist("service_ids"), role, specialty)
    counter = _read_counter(doctor, branch_id)
    return {
        "employee_id": employee_id, "full_name": full_name, "email": email,
        "role": role, "specialty": specialty, "branch_id": branch_id,
        "assigned_services": services,
    }, password, counter


@hod_view_bp.route("/doctors")
@login_required
@require_role(UserRole.HEAD_OF_DEPARTMENT)
def doctors():
    doctors = (User.query.filter(User.role.in_(_MANAGED_ROLES))
               .order_by(User.is_active.desc(), User.full_name).all())
    return render_template(
        "hod/doctors.html", doctors=doctors,
        counters={doctor.id: _counter_of(doctor) for doctor in doctors},
    )


@hod_view_bp.route("/doctors/new", methods=["GET", "POST"])
@login_required
@require_role(UserRole.HEAD_OF_DEPARTMENT)
@audit_action("create_user")
def doctor_new():
    if request.method != "POST":
        return _form_page(None)
    try:
        fields, password, counter = _read_form(None)
    except UserInputError as error:
        flash(str(error), "danger")
        return _form_page(None)
    # The Head of Department chose this password; the doctor must replace it.
    doctor = User(**fields, must_change_password=True)
    doctor.set_password(password)
    db.session.add(doctor)
    try:
        db.session.flush()
        _assign_counter(doctor, counter)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("Email or employee ID already registered.", "danger")
        return _form_page(None)
    AuditService.log(current_user.id, "user_created_detail",
                     {"user_id": doctor.id,
                      "after": {**user_service.snapshot(doctor), "counter": counter}})
    flash("Doctor account created. They will be asked to choose their own password.",
          "success")
    return redirect(url_for("hod_view.doctors"))


@hod_view_bp.route("/doctors/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@require_role(UserRole.HEAD_OF_DEPARTMENT)
@audit_action("update_user")
def doctor_edit(user_id):
    doctor = _doctor_or_404(user_id)
    if request.method != "POST":
        return _form_page(doctor)
    held = _counter_of(doctor)
    before = {**user_service.snapshot(doctor), "counter": held.label if held else ""}
    is_active = bool(request.form.get("is_active"))
    try:
        fields, password, counter = _read_form(doctor)
        if fields["branch_id"] != doctor.branch_id or not is_active:
            _check_not_seeing_patient(doctor)
    except UserInputError as error:
        db.session.rollback()
        flash(str(error), "danger")
        return _form_page(doctor)
    for name, value in fields.items():
        setattr(doctor, name, value)
    doctor.is_active = is_active
    if password:
        doctor.set_password(password)
        doctor.must_change_password = True
    try:
        # An inactive doctor gives up their counter for someone else to use.
        _assign_counter(doctor, counter if is_active else "")
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("Email or employee ID already registered.", "danger")
        return _form_page(doctor)
    held = _counter_of(doctor)
    changes = AuditService.diff(before, {
        **user_service.snapshot(doctor), "counter": held.label if held else ""})
    if password:
        changes["password"] = "reset"
    AuditService.log(current_user.id, "user_updated_detail",
                     {"user_id": doctor.id, "changes": changes})
    flash("Doctor updated.", "success")
    return redirect(url_for("hod_view.doctors"))


@hod_view_bp.post("/doctors/<int:user_id>/deactivate")
@login_required
@require_role(UserRole.HEAD_OF_DEPARTMENT)
@audit_action("deactivate_user")
def doctor_deactivate(user_id):
    doctor = _doctor_or_404(user_id)
    try:
        _check_not_seeing_patient(doctor)
    except UserInputError as error:
        flash(str(error), "danger")
        return redirect(url_for("hod_view.doctors"))
    doctor.is_active = False
    _assign_counter(doctor, "")
    db.session.commit()
    flash(f"{doctor.full_name} has been deactivated.", "success")
    return redirect(url_for("hod_view.doctors"))
