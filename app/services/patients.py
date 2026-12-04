"""Patient-record helpers shared by the admin and manager pages."""
from app.models import QueueToken


def latest_visit_notes(customer_ids, branch_id=None):
    """{customer_id: most recent per-visit condition summary}."""
    if not customer_ids:
        return {}
    query = (QueueToken.query
             .filter(QueueToken.customer_id.in_(customer_ids),
                     QueueToken.condition_summary.isnot(None))
             .order_by(QueueToken.completed_at.desc(), QueueToken.id.desc()))
    if branch_id is not None:
        query = query.filter(QueueToken.branch_id == branch_id)
    notes = {}
    for token in query:
        notes.setdefault(token.customer_id, token)
    return notes
