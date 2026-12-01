import logging

from app.extensions import socketio
from app.models import ACTIVE_STATUSES, QueueToken, TokenStatus
from app.utils.timeutil import local_today

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 10


def build_display_state(branch) -> dict:
    """Public queue state for a location. The REST endpoint and the live
    Socket.IO push both use this, so the ordering is always the same.

    Only display-level data belongs here: no patient names or priority
    reasons.
    """
    today = local_today()
    serving = (QueueToken.query
               .filter(QueueToken.branch_id == branch.id,
                       QueueToken.status.in_(ACTIVE_STATUSES),
                       QueueToken.queue_date == today)
               .order_by(QueueToken.called_at.desc(), QueueToken.id.desc())
               .all())
    waiting_query = QueueToken.query.filter_by(
        branch_id=branch.id, status=TokenStatus.WAITING, queue_date=today)
    waiting_next = (waiting_query
                    .order_by(QueueToken.is_priority.desc(), QueueToken.id.asc())
                    .limit(5).all())

    return {
        "branch_id":     branch.id,
        "branch":        branch.name,
        "waiting_count": waiting_query.count(),
        "serving": [{
            "token":        t.token_number,
            "counter":      t.counter.label if t.counter else "",
            "service":      t.service_type.name,
            "service_code": t.service_type.code,
            "is_priority":  t.is_priority,
        } for t in serving],
        "next": [{
            "token":        t.token_number,
            "service":      t.service_type.name,
            "service_code": t.service_type.code,
            "is_priority":  t.is_priority,
        } for t in waiting_next],
    }


def patient_history(token) -> dict:
    """The patient's standing summary and earlier completed visits.

    Patients are identified by mobile number, which relatives may share, so
    each visit carries the name given at the time.
    """
    query = QueueToken.query.filter(
        QueueToken.customer_id == token.customer_id,
        QueueToken.id != token.id,
        QueueToken.status == TokenStatus.COMPLETED,
    )
    visits = (query
              .order_by(QueueToken.queue_date.desc(), QueueToken.id.desc())
              .limit(HISTORY_LIMIT).all())
    current_name = token.display_name.strip().casefold()
    return {
        "summary": token.customer.condition_summary,
        "total":   query.count(),
        "visits": [{
            "date":       v.queue_date.isoformat(),
            "service":    v.service_type.name,
            "location":   v.branch.name,
            "name":       v.display_name,
            "other_name": v.display_name.strip().casefold() != current_name,
            "note":       v.condition_summary,
        } for v in visits],
    }


def referral_info(token):
    """Where a referred patient came from, or None."""
    source = token.transferred_from
    if source is None:
        return None
    return {
        "token_number": source.token_number,
        "service":      source.service_type.name,
        "note":         source.condition_summary,
    }


def serving_payload(token) -> dict:
    """What the staff console needs to show the patient being served."""
    return {
        "token_id":        token.id,
        "token_number":    token.token_number,
        "customer_name":   token.display_name,
        "service":         token.service_type.name,
        "service_type_id": token.service_type_id,
        "referred_from":   referral_info(token),
        "status":          token.status.value,
        "is_priority":     token.is_priority,
        "priority_reason": token.priority_reason.value,
        "counter":         token.counter.label if token.counter else None,
        "counter_id":      token.counter_id,
        "history":         patient_history(token),
    }


def push_queue_update(branch_id: int):
    """Emit live queue state to all SocketIO clients watching this branch."""
    from app.extensions import db
    from app.models import Branch
    try:
        branch = db.session.get(Branch, branch_id)
        if branch is None:
            return
        payload = build_display_state(branch)
        socketio.emit("queue_update", payload, room=f"branch_{branch_id}")
        logger.debug("Pushed queue update for branch %s: %s waiting",
                     branch_id, payload["waiting_count"])
    except Exception:
        logger.exception("push_queue_update failed")


def push_appointments_changed(branch_id: int):
    """Tell signed-in dashboards that a location's appointment requests changed.

    The event carries no patient data: each dashboard reloads its own table,
    so the usual page permissions decide what it may show.
    """
    try:
        socketio.emit("appointments_changed", {"branch_id": branch_id},
                      to=[f"staff_branch_{branch_id}", "admins"])
    except Exception:
        logger.exception("push_appointments_changed failed")
