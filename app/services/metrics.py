"""Dashboard metrics, computed from real data.

Every function returns None when there isn't enough data; templates show
"—" for None instead of a made-up number.
"""
from datetime import timedelta

from sqlalchemy import func

from app.extensions import db
from app.models import QueueToken, SatisfactionRating, ServiceType, TokenStatus, User
from app.utils.timeutil import minutes_between, utcnow

ONLINE_WINDOW = timedelta(minutes=5)
ACTIVE_WINDOW = timedelta(minutes=15)


def _avg(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values)) if values else None


def day_totals(branch_id, day) -> dict:
    """A location's tokens for one day by outcome, in a single query."""
    rows = (db.session.query(QueueToken.status, QueueToken.is_priority, func.count(QueueToken.id))
            .filter(QueueToken.branch_id == branch_id, QueueToken.queue_date == day)
            .group_by(QueueToken.status, QueueToken.is_priority).all())
    totals = {"total": 0, "completed": 0, "waiting": 0, "priority_waiting": 0}
    for status, is_priority, count in rows:
        totals["total"] += count
        if status == TokenStatus.COMPLETED:
            totals["completed"] += count
        elif status == TokenStatus.WAITING:
            totals["waiting"] += count
            if is_priority:
                totals["priority_waiting"] += count
    totals["completion_pct"] = (round(totals["completed"] / totals["total"] * 100)
                                if totals["total"] else 0)
    return totals


def rating_stats(day, branch_id=None, served_by=None):
    """(average rating rounded to 0.1 or None, number of ratings) for visits
    on `day`, optionally for one location and/or one staff member."""
    query = (db.session.query(func.avg(SatisfactionRating.rating), func.count(SatisfactionRating.id))
             .join(QueueToken, SatisfactionRating.token_id == QueueToken.id)
             .filter(QueueToken.queue_date == day))
    if branch_id is not None:
        query = query.filter(QueueToken.branch_id == branch_id)
    if served_by is not None:
        query = query.filter(QueueToken.served_by == served_by)
    average, count = query.one()
    return (round(float(average), 1) if average is not None else None), count or 0


def service_breakdown(branch_id, day) -> list:
    """[(service name, code, tokens)] for each service with tokens at a
    location on one day, by name."""
    return (db.session.query(ServiceType.name, ServiceType.code, func.count(QueueToken.id))
            .join(QueueToken, QueueToken.service_type_id == ServiceType.id)
            .filter(QueueToken.branch_id == branch_id, QueueToken.queue_date == day)
            .group_by(ServiceType.id, ServiceType.name, ServiceType.code)
            .order_by(ServiceType.name)
            .all())


def daily_counts(branch_id, end, days) -> list:
    """[(date, tokens)] for the `days` days ending on `end`, oldest first,
    including days with no tokens. One query for the whole range."""
    start = end - timedelta(days=days - 1)
    counts = dict(db.session.query(QueueToken.queue_date, func.count(QueueToken.id))
                  .filter(QueueToken.branch_id == branch_id,
                          QueueToken.queue_date.between(start, end))
                  .group_by(QueueToken.queue_date).all())
    return [(day, counts.get(day, 0))
            for day in (start + timedelta(days=offset) for offset in range(days))]


def pct_change(current, previous):
    """Percent change, or None when there is no baseline."""
    if not previous:
        return None
    return round((current - previous) * 100 / previous)


def avg_service_minutes(tokens):
    return _avg(t.service_duration_minutes for t in tokens
                if t.status == TokenStatus.COMPLETED)


def avg_wait_minutes(branch_id, day):
    """Average minutes from registration to being called, for one day."""
    tokens = QueueToken.query.filter(
        QueueToken.branch_id == branch_id,
        QueueToken.queue_date == day,
        QueueToken.called_at.isnot(None),
    ).all()
    return _avg(minutes_between(t.issued_at, t.called_at) for t in tokens)


def officer_summary(user, day):
    """Served today, change vs yesterday, and average consultation time."""
    def completed_on(d):
        return QueueToken.query.filter_by(
            served_by=user.id, queue_date=d, status=TokenStatus.COMPLETED).all()

    today_tokens = completed_on(day)
    yesterday_count = len(completed_on(day - timedelta(days=1)))
    return {
        "served_today": len(today_tokens),
        "served_delta": len(today_tokens) - yesterday_count,
        "avg_service_min": avg_service_minutes(today_tokens),
    }


def branch_day_comparison(branch_id, day):
    """Today's token count vs the same weekday last week."""
    today = QueueToken.query.filter_by(branch_id=branch_id, queue_date=day).count()
    last_week = QueueToken.query.filter_by(
        branch_id=branch_id, queue_date=day - timedelta(days=7)).count()
    return pct_change(today, last_week)


def officer_avg_minutes(user_id, day):
    tokens = QueueToken.query.filter_by(
        served_by=user_id, queue_date=day, status=TokenStatus.COMPLETED).all()
    return avg_service_minutes(tokens)


def is_recently_active(user, window=ACTIVE_WINDOW):
    from app.utils.timeutil import as_utc
    last = as_utc(user.last_seen)
    return last is not None and utcnow() - last <= window


def online_now():
    cutoff = (utcnow() - ONLINE_WINDOW).replace(tzinfo=None)
    return User.query.filter(User.is_active.is_(True), User.last_seen >= cutoff).count()
