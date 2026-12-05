"""Services and medical specialties pages, shared by Admins and Heads of Department.

Registered on the admin blueprint, so the URLs stay under /admin/services.
"""
import re
from collections import Counter

from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    OPEN_STATUSES, ROLE_LABELS, AuditLog, QueueToken, ServiceType, Specialty, User, UserRole,
)
from app.utils.decorators import require_role
from app.utils.timeutil import local_today
from app.views import admin_view_bp


# Non-doctor roles a service can be assigned to.
_OTHER_ROLE_LABELS = {
    role.value: ROLE_LABELS[role]
    for role in (
        UserRole.OPD,
        UserRole.PHARMACY,
        UserRole.LOBBY_OFFICER,
        UserRole.LOAN_OFFICER,
        UserRole.SPECIALIST_DOCTOR,
    )
}

# Who may use the Services pages.
_SERVICE_MANAGERS = (UserRole.ADMIN, UserRole.HEAD_OF_DEPARTMENT)


def _specialty_labels():
    """Medical specialties a service can be assigned to."""
    return {specialty.code: specialty.name
            for specialty in Specialty.query.order_by(Specialty.id)}


def _service_role_labels():
    return {**_specialty_labels(), **_OTHER_ROLE_LABELS}


def _specialty_name(value):
    name = " ".join(value.split())
    if not any(character.isalpha() for character in name):
        raise ValueError("Enter a name for the specialty.")
    if len(name) > 80:
        raise ValueError("Specialty name must be 80 characters or fewer.")
    taken = {label.casefold() for label in ROLE_LABELS.values()}
    taken.update(label.casefold() for label in _specialty_labels().values())
    if name.casefold() in taken:
        raise ValueError("A specialty or staff role with that name already exists.")
    return name


def _specialty_code(name):
    """A new identifier that clashes with no role name or other specialty."""
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "specialty"
    taken = {role.value for role in UserRole} | set(_specialty_labels())
    candidate, number = base[:24], 1
    while candidate in taken:
        number += 1
        candidate = f"{base[:23 - len(str(number))]}_{number}"
    return candidate


def _service_code(name, existing_codes):
    base = re.sub(r"[^A-Z0-9]", "", name.upper())
    if not base:
        raise ValueError("Service name must contain letters or numbers.")

    candidate = base[:5]
    if candidate not in existing_codes:
        return candidate

    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    for suffix in range(1, 36 ** 5):
        suffix_text = ""
        remaining = suffix
        while remaining:
            remaining, digit = divmod(remaining, 36)
            suffix_text = alphabet[digit] + suffix_text
        candidate = f"{base[:5 - len(suffix_text)]}{suffix_text}"
        if candidate not in existing_codes:
            return candidate
    raise ValueError("No available service codes remain.")


def _service_prefix(name, existing_prefixes):
    base = re.sub(r"[^A-Z0-9]", "", name.upper())
    if not base:
        raise ValueError("Service name must contain letters or numbers.")

    candidates = [character for character in base]
    candidates.extend(
        character for character in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        if character not in candidates
    )
    for candidate in candidates:
        if candidate not in existing_prefixes:
            return candidate

    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    for first in alphabet:
        for second in alphabet:
            candidate = first + second
            if candidate not in existing_prefixes:
                return candidate
    raise ValueError("No available token prefixes remain.")


def _validated_service_name(name, exclude_id=None):
    name = name.strip()
    if not name:
        raise ValueError("Enter a name for the service.")
    if len(name) > 80:
        raise ValueError("Service name must be 80 characters or fewer.")

    duplicate = ServiceType.query.filter(
        func.lower(ServiceType.name) == name.lower(),
        ServiceType.is_deleted.is_(False),
    )
    if exclude_id is not None:
        duplicate = duplicate.filter(ServiceType.id != exclude_id)
    if duplicate.first():
        raise ValueError("A service with that name already exists.")
    return name


def _validated_service_updates(service, form):
    name = _validated_service_name(form.get("name", ""), exclude_id=service.id)

    prefix = form.get("prefix", "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,2}", prefix):
        raise ValueError("Token prefix must be one or two letters or numbers.")
    duplicate_prefix = ServiceType.query.filter(
        func.upper(ServiceType.prefix) == prefix,
        ServiceType.id != service.id,
    ).first()
    if duplicate_prefix:
        raise ValueError("That token prefix is already in use.")

    try:
        avg_service_min = int(form.get("avg_service_min", ""))
    except (TypeError, ValueError):
        raise ValueError("Average service time must be a whole number.")
    if not 1 <= avg_service_min <= 240:
        raise ValueError("Average service time must be between 1 and 240 minutes.")

    # Roles are managed with the add/remove controls; only replace them when
    # the form explicitly submits a role list.
    if "allowed_roles" in form:
        allowed_roles = form.getlist("allowed_roles")
        if any(role not in _service_role_labels() for role in allowed_roles):
            raise ValueError("Select valid staff roles for this service.")
    else:
        allowed_roles = list(service.allowed_roles or [])

    return name, prefix, avg_service_min, allowed_roles


@admin_view_bp.route("/services", methods=["GET", "POST"])
@login_required
@require_role(*_SERVICE_MANAGERS)
def services():
    if request.method == "POST":
        return _add_service()

    services = ServiceType.query.filter_by(is_deleted=False).order_by(
        ServiceType.is_active.desc(), ServiceType.name
    ).all()
    # One query for specialties feeds every label on the page.
    specialties = Specialty.query.order_by(Specialty.name).all()
    specialty_labels = {specialty.code: specialty.name for specialty in specialties}
    service_counts = Counter(
        code for service in services for code in set(service.allowed_roles or ()))
    return render_template(
        "admin/services.html",
        services=services,
        active_service_count=sum(service.is_active for service in services),
        role_labels={**specialty_labels, **_OTHER_ROLE_LABELS},
        specialty_labels=specialty_labels,
        specialties=specialties,
        service_counts=service_counts,
        doctor_counts=dict(
            db.session.query(User.specialty_id, func.count(User.id))
            .filter(User.specialty_id.isnot(None))
            .group_by(User.specialty_id).all()),
    )


def _add_service():
    try:
        new_name = _validated_service_name(request.form.get("new_name", ""))
        specialties = list(dict.fromkeys(request.form.getlist("specialties")))
        if any(role not in _specialty_labels() for role in specialties):
            raise ValueError("Select valid medical specialties.")

        existing_services = ServiceType.query.all()
        new_service = ServiceType(
            code=_service_code(new_name, {service.code for service in existing_services}),
            name=new_name,
            prefix=_service_prefix(new_name, {service.prefix for service in existing_services}),
            avg_service_min=10,
            allowed_roles=specialties,
        )
        db.session.add(new_service)
        db.session.add(AuditLog(
            user_id=current_user.id,
            action="add_service",
            payload={"service_code": new_service.code, "service_name": new_name,
                     "allowed_roles": specialties},
            ip_address=request.remote_addr,
        ))
        db.session.commit()
    except (TypeError, ValueError) as error:
        db.session.rollback()
        flash(str(error), "danger")
        return redirect(url_for("admin_view.services"))

    if specialties:
        flash(f"Service {new_name} added.", "success")
    else:
        flash(f"Service {new_name} added. No one can call it yet: assign a specialty "
              "or staff role to it.", "warning")
    return redirect(url_for("admin_view.services"))


@admin_view_bp.post("/specialties")
@login_required
@require_role(*_SERVICE_MANAGERS)
def specialty_add():
    try:
        name = _specialty_name(request.form.get("specialty_name", ""))
        specialty = Specialty(code=_specialty_code(name), name=name)
        db.session.add(specialty)
        db.session.add(AuditLog(
            user_id=current_user.id,
            action="add_specialty",
            payload={"specialty_code": specialty.code, "specialty_name": name},
            ip_address=request.remote_addr,
        ))
        db.session.commit()
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("A specialty with that name already exists.", "danger")
    else:
        flash(f"Specialty {name} added. Assign it to the services it handles.",
              "success")
    return redirect(url_for("admin_view.services"))


@admin_view_bp.post("/specialties/<int:specialty_id>/delete")
@login_required
@require_role(*_SERVICE_MANAGERS)
def specialty_delete(specialty_id):
    specialty = db.get_or_404(Specialty, specialty_id)
    # Deactivated accounts count too: they still refer to the specialty.
    doctors = User.query.filter_by(specialty_id=specialty.id).count()
    if doctors:
        flash(f"{doctors} doctor account(s), including deactivated ones, have the "
              f"{specialty.name} specialty. Change their specialty first.", "danger")
        return redirect(url_for("admin_view.services"))

    for service in ServiceType.query.all():
        if specialty.code in (service.allowed_roles or []):
            # Assign a new list so the JSON column change is detected.
            service.allowed_roles = [
                role for role in service.allowed_roles if role != specialty.code]
    name = specialty.name
    db.session.add(AuditLog(
        user_id=current_user.id,
        action="delete_specialty",
        payload={"specialty_code": specialty.code, "specialty_name": name},
        ip_address=request.remote_addr,
    ))
    db.session.delete(specialty)
    db.session.commit()
    flash(f"Specialty {name} deleted.", "success")
    return redirect(url_for("admin_view.services"))


def _service_or_404(service_id):
    return ServiceType.query.filter_by(id=service_id, is_deleted=False).first_or_404()


def _queued_today(service):
    return QueueToken.query.filter(
        QueueToken.service_type_id == service.id,
        QueueToken.queue_date == local_today(),
        QueueToken.status.in_(OPEN_STATUSES),
    ).count()


@admin_view_bp.post("/services/<int:service_id>/edit")
@login_required
@require_role(*_SERVICE_MANAGERS)
def service_edit(service_id):
    service = _service_or_404(service_id)
    try:
        name, prefix, avg_service_min, allowed_roles = _validated_service_updates(
            service, request.form
        )
    except ValueError as error:
        flash(str(error), "danger")
        return redirect(url_for("admin_view.services"))

    service.name = name
    service.prefix = prefix
    service.avg_service_min = avg_service_min
    service.allowed_roles = allowed_roles
    db.session.add(AuditLog(
        user_id=current_user.id,
        action="update_service",
        payload={
            "service_code": service.code,
            "service_name": service.name,
            "service_prefix": service.prefix,
            "avg_service_min": service.avg_service_min,
            "allowed_roles": service.allowed_roles,
        },
        ip_address=request.remote_addr,
    ))
    db.session.commit()
    flash("Service updated successfully.", "success")
    return redirect(url_for("admin_view.services"))


@admin_view_bp.post("/services/<int:service_id>/roles")
@login_required
@require_role(*_SERVICE_MANAGERS)
def service_roles(service_id):
    service = _service_or_404(service_id)
    action = request.form.get("action")
    role = request.form.get("role", "")
    role_labels = _service_role_labels()
    if action not in {"add", "remove"} or role not in role_labels:
        flash("Select a valid staff role.", "danger")
        return redirect(url_for("admin_view.services"))

    current_roles = list(service.allowed_roles or [])
    role_label = role_labels[role]
    if action == "add":
        if role in current_roles:
            flash(f"{role_label} can already call {service.name}.", "info")
            return redirect(url_for("admin_view.services"))
        current_roles.append(role)
    else:
        if role not in current_roles:
            flash(f"{role_label} is not allowed to call {service.name}.", "info")
            return redirect(url_for("admin_view.services"))
        current_roles.remove(role)

    # Assign a new list so the JSON column change is detected.
    service.allowed_roles = current_roles
    db.session.add(AuditLog(
        user_id=current_user.id,
        action=f"{action}_service_role",
        payload={
            "service_code": service.code,
            "service_name": service.name,
            "role": role,
            "allowed_roles": current_roles,
        },
        ip_address=request.remote_addr,
    ))
    db.session.commit()
    flash(
        f"{role_label} {'added to' if action == 'add' else 'removed from'} {service.name}.",
        "success",
    )
    return redirect(url_for("admin_view.services"))


@admin_view_bp.post("/services/<int:service_id>/status")
@login_required
@require_role(*_SERVICE_MANAGERS)
def service_status(service_id):
    service = _service_or_404(service_id)
    action = request.form.get("action")
    if action not in {"activate", "deactivate"}:
        flash("Invalid service action.", "danger")
        return redirect(url_for("admin_view.services"))

    if action == "deactivate":
        pending = _queued_today(service)
        if pending:
            flash(f"{pending} patient(s) are still queued for {service.name}. "
                  "Serve, transfer or mark them before deactivating the service.", "danger")
            return redirect(url_for("admin_view.services"))

    service.is_active = action == "activate"
    db.session.add(AuditLog(
        user_id=current_user.id,
        action=f"{action}_service",
        payload={"service_code": service.code, "service_name": service.name},
        ip_address=request.remote_addr,
    ))
    db.session.commit()
    flash(
        f"Service {service.name} {'activated' if service.is_active else 'deactivated'}.",
        "success",
    )
    return redirect(url_for("admin_view.services"))


@admin_view_bp.post("/services/<int:service_id>/delete")
@login_required
@require_role(*_SERVICE_MANAGERS)
def service_delete(service_id):
    """Delete the service only; records linked to it are never removed."""
    service = _service_or_404(service_id)
    pending = _queued_today(service)
    if pending:
        flash(f"{pending} patient(s) are still queued for {service.name}. "
              "Serve, transfer or mark them before deleting the service.", "danger")
        return redirect(url_for("admin_view.services"))

    linked = bool(service.tokens.count() or service.assigned_users)
    db.session.add(AuditLog(
        user_id=current_user.id,
        action="delete_service",
        payload={"service_code": service.code, "service_name": service.name,
                 "records_kept": linked},
        ip_address=request.remote_addr,
    ))
    if linked:
        service.is_deleted = True
        service.is_active = False
    else:
        db.session.delete(service)
    db.session.commit()
    flash(f"Service {service.name} deleted.", "success")
    return redirect(url_for("admin_view.services"))
