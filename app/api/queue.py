import logging

from flask import jsonify, request
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError

from app.api import queue_bp
from app.extensions import db
from app.models import (
    STAFF_ROLES, Branch,
    Counter, PriorityReason, QueueToken, SatisfactionRating,
    ServiceType, TokenStatus,
)
from app.services.notification_service import (
    build_display_state, referral_info, serving_payload,
)
from app.services.queue_service import QueueService, TokenActionError
from app.utils.decorators import audit_action, require_role
from app.utils.timeutil import iso_local, local_today
from app.utils.validators import (
    MOBILE_INPUT_RE, clean_person_name,
)

logger = logging.getLogger(__name__)

PRIORITY_CHOICES = "none, emergency, urgent, elderly, pregnant, disabled, or child"


@queue_bp.errorhandler(TokenActionError)
def handle_token_action_error(error):
    db.session.rollback()
    return jsonify({"error": str(error)}), error.status_code


def _json_dict():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _public_token_or_404(token_ref) -> QueueToken:
    return QueueToken.query.filter_by(public_ref=token_ref).first_or_404()


# ── public: registration and token status ─────────────────────────────────
@queue_bp.get("/branch/<string:branch_code>/info")
def branch_info(branch_code):
    branch = Branch.query.filter_by(code=branch_code.upper(), is_active=True).first_or_404()
    waiting = QueueToken.query.filter(
        QueueToken.branch_id == branch.id,
        QueueToken.queue_date == local_today(),
        QueueToken.status == TokenStatus.WAITING,
    ).count()
    return jsonify({
        "id": branch.id, "name": branch.name, "city": branch.city,
        "phone": branch.phone, "waiting_now": waiting,
        "avg_wait_min": QueueService.branch_wait_estimate(branch.id),
    })


@queue_bp.post("/register")
def register():
    data = _json_dict()
    if data is None:
        return jsonify({"error": "A JSON object is required"}), 400
    required = ["branch_id", "full_name", "mobile", "service_type_id"]
    missing  = [f for f in required if not data.get(f)]
    if missing:
        return jsonify({"error": f"Missing fields: {', '.join(missing)}"}), 400

    try:
        branch_id = int(data["branch_id"])
        service_type_id = int(data["service_type_id"])
    except (ValueError, TypeError, OverflowError):
        return jsonify({"error": "branch_id and service_type_id must be integers"}), 400

    try:
        full_name = clean_person_name(data["full_name"])
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    mobile = str(data["mobile"]).strip()
    if not MOBILE_INPUT_RE.fullmatch(mobile):
        return jsonify({"error": "Valid mobile number is required"}), 400

    custom_reason = data.get("custom_reason")
    if custom_reason is not None:
        custom_reason = str(custom_reason).strip()[:500] or None

    try:
        priority_reason = PriorityReason[str(data.get("priority_reason") or "NONE").upper()]
    except KeyError:
        return jsonify({"error": f"Invalid priority reason. Choose {PRIORITY_CHOICES}."}), 400

    try:
        result = QueueService.register_customer(
            branch_id=branch_id,
            full_name=full_name,
            mobile=mobile,
            service_type_id=service_type_id,
            custom_reason=custom_reason,
            priority_reason=priority_reason,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Registration failed")
        return jsonify({"error": "Registration failed. Please try again."}), 500

    token = result.token
    position = QueueService.get_position(token)
    return jsonify({
        "token_id":           token.id,
        "token_ref":          token.public_ref,
        "token_number":       token.token_number,
        "service":            token.service_type.name,
        "service_code":       token.service_type.code,
        "position":           position,
        "estimated_wait":     QueueService.estimate_wait(token, position),
        "is_priority":        token.is_priority,
        "priority_requested": token.priority_requested.value if token.priority_requested else None,
        "branch_name":        token.branch.name,
        "existing":           result.existing,
    }), 200 if result.existing else 201


@queue_bp.get("/token/<string:token_ref>/status")
def token_status(token_ref):
    token = _public_token_or_404(token_ref)
    position = QueueService.get_position(token) if token.status == TokenStatus.WAITING else 0
    now_serving = (QueueToken.query
                   .filter_by(branch_id=token.branch_id,
                              service_type_id=token.service_type_id,
                              queue_date=token.queue_date)
                   .filter(QueueToken.status.in_([TokenStatus.CALLED, TokenStatus.SERVING]))
                   .order_by(QueueToken.called_at.desc())
                   .first())
    return jsonify({
        "token_number":   token.token_number,
        "status":         token.status.value,
        "position":       position,
        "estimated_wait": QueueService.estimate_wait(token, position),
        "now_serving":    now_serving.token_number if now_serving else None,
        "service":        token.service_type.name,
        "branch":         token.branch.name,
        "counter":        token.counter.label if token.counter else None,
        "rooms":          QueueService.rooms_for_token(token),
        "called_at":      iso_local(token.called_at),
        "transferred_to": (token.transferred_to.public_ref
                           if token.transferred_to else None),
    })


@queue_bp.post("/token/<string:token_ref>/rate")
def rate_service(token_ref):
    data = _json_dict() or {}

    try:
        rating_val = int(data.get("rating", 0))
    except (ValueError, TypeError, OverflowError):
        return jsonify({"error": "rating must be an integer"}), 400

    if not (1 <= rating_val <= 5):
        return jsonify({"error": "Rating must be between 1 and 5"}), 400

    token = _public_token_or_404(token_ref)
    if token.status != TokenStatus.COMPLETED:
        return jsonify({"error": "Only completed visits can be rated"}), 409
    if token.rating:
        return jsonify({"error": "Token already rated"}), 409

    comment = str(data.get("comment") or "").strip()[:500]
    try:
        db.session.add(SatisfactionRating(token_id=token.id, rating=rating_val, comment=comment))
        db.session.commit()
        return jsonify({"message": "Rating submitted. Thank you!"})
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Rating failed for token %s", token.id)
        return jsonify({"error": "Failed to submit rating"}), 500


# ── staff actions ─────────────────────────────────────────────────────────
@queue_bp.post("/call-next")
@login_required
@require_role(*STAFF_ROLES)
@audit_action("call_next")
def call_next():
    data       = _json_dict() or {}
    counter_id = data.get("counter_id")

    if counter_id is not None:
        try:
            counter_id = int(counter_id)
        except (ValueError, TypeError, OverflowError):
            return jsonify({"error": "counter_id must be an integer"}), 400
        counter = db.session.get(Counter, counter_id)
        if not counter or counter.branch_id != current_user.branch_id:
            return jsonify({"error": "Invalid counter"}), 400

    try:
        token = QueueService.call_next(current_user, counter_id)
    except TokenActionError:
        raise
    except Exception:
        db.session.rollback()
        logger.exception("call_next failed")
        return jsonify({"error": "Unable to call the next patient"}), 500
    if not token:
        return jsonify({"message": "No customers waiting"}), 204
    return jsonify(serving_payload(token))


@queue_bp.get("/current")
@login_required
@require_role(*STAFF_ROLES)
def current_token():
    """The patient this staff member is serving, so a reloaded console can resume."""
    token = QueueService.open_token_for(current_user)
    return jsonify(serving_payload(token) if token else None)


@queue_bp.post("/token/<int:token_id>/start")
@login_required
@require_role(*STAFF_ROLES)
@audit_action("start_service")
def start_service(token_id):
    token = QueueService.start_service(token_id, current_user)
    return jsonify({"message": "Consultation started", "token": token.token_number})


@queue_bp.post("/token/<int:token_id>/complete")
@login_required
@require_role(*STAFF_ROLES)
@audit_action("complete_service")
def complete_service(token_id):
    payload = _json_dict() or {}
    condition_summary = payload.get("condition_summary")
    if condition_summary is not None:
        if not isinstance(condition_summary, str):
            return jsonify({"error": "Condition summary must be text."}), 400
        condition_summary = condition_summary.strip()
        if len(condition_summary) > 500:
            return jsonify({"error": "Condition summary must be 500 characters or fewer."}), 400
    token = QueueService.complete_service(token_id, current_user, condition_summary or None)
    return jsonify({"message": "Service completed", "token": token.token_number})


@queue_bp.post("/token/<int:token_id>/no-show")
@login_required
@require_role(*STAFF_ROLES)
@audit_action("mark_no_show")
def mark_no_show(token_id):
    token = QueueService.mark_no_show(token_id, current_user)
    return jsonify({"message": "Marked as no-show", "token": token.token_number})


@queue_bp.post("/token/<int:token_id>/priority")
@login_required
@require_role(*STAFF_ROLES)
@audit_action("set_priority")
def upgrade_priority(token_id):
    data   = _json_dict() or {}
    reason = str(data.get("priority_reason") or "").upper()
    try:
        priority_reason = PriorityReason[reason]
    except KeyError:
        return jsonify({"error": f"Invalid priority reason. Choose {PRIORITY_CHOICES}."}), 400

    token = QueueService.upgrade_priority(token_id, priority_reason, current_user)
    message = "Priority removed" if priority_reason == PriorityReason.NONE else "Priority set"
    return jsonify({"message": message, "token": token.token_number})


@queue_bp.post("/token/<int:token_id>/transfer")
@login_required
@require_role(*STAFF_ROLES)
@audit_action("transfer_token")
def transfer_token(token_id):
    """Refer a patient to another service queue."""
    data = _json_dict() or {}
    try:
        service_type_id = int(data.get("service_type_id"))
    except (ValueError, TypeError, OverflowError):
        return jsonify({"error": "Select a service"}), 400

    priority_reason = None
    if data.get("priority_reason"):
        try:
            priority_reason = PriorityReason[str(data["priority_reason"]).upper()]
        except KeyError:
            return jsonify({"error": f"Invalid priority reason. Choose {PRIORITY_CHOICES}."}), 400

    note = data.get("note")
    if note is not None:
        if not isinstance(note, str):
            return jsonify({"error": "Referral note must be text."}), 400
        note = note.strip()
        if len(note) > 500:
            return jsonify({"error": "Referral note must be 500 characters or fewer."}), 400

    token = QueueService.transfer_token(
        token_id, service_type_id, current_user, priority_reason, note or None)
    return jsonify({
        "message":   "Patient referred",
        "token":     token.transferred_from.token_number,
        "new_token": token.token_number,
        "service":   token.service_type.name,
    })


@queue_bp.get("/waiting")
@login_required
@require_role(*STAFF_ROLES)
def get_waiting():
    service_ids = [s.id for s in ServiceType.query.filter(
        ServiceType.code.in_(current_user.allowed_service_codes)).all()]
    tokens = (QueueToken.query
              .filter_by(branch_id=current_user.branch_id,
                         status=TokenStatus.WAITING,
                         queue_date=local_today())
              .filter(QueueToken.service_type_id.in_(service_ids))
              .order_by(QueueToken.is_priority.desc(), QueueToken.id.asc())
              .all())
    return jsonify([{
        "id":                 t.id,
        "token_number":       t.token_number,
        "customer_name":      t.display_name,
        "service":            t.service_type.name,
        "service_code":       t.service_type.code,
        "service_type_id":    t.service_type_id,
        "referred_from":      referral_info(t),
        "is_priority":        t.is_priority,
        "priority_reason":    t.priority_reason.value,
        "priority_requested": t.priority_requested.value if t.priority_requested else None,
        "estimated_wait":     QueueService.estimate_wait(t),
        "issued_at":          iso_local(t.issued_at),
        "custom_reason":      t.custom_reason,
    } for t in tokens])


@queue_bp.get("/display/<string:branch_code>")
def display_state(branch_code):
    branch = Branch.query.filter_by(code=branch_code.upper(), is_active=True).first_or_404()
    return jsonify(build_display_state(branch))
