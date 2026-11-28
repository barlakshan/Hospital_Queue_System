"""Patient reviews (star rating + optional comment) for one location.

Reviews are scoped by the visit's branch and dated by the visit's queue_date,
the same way as the dashboard's satisfaction figure.
"""
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import QueueToken, SatisfactionRating, User


def _filtered(query, branch_id, since=None, officer_id=None):
    query = (query.join(QueueToken, SatisfactionRating.token_id == QueueToken.id)
             .filter(QueueToken.branch_id == branch_id))
    if since is not None:
        query = query.filter(QueueToken.queue_date >= since)
    if officer_id is not None:
        query = query.filter(QueueToken.served_by == officer_id)
    return query


def _has_comment():
    return func.coalesce(SatisfactionRating.comment, "") != ""


def summary(branch_id, since=None, officer_id=None):
    """Total, average, star breakdown and number of written comments."""
    rows = _filtered(db.session.query(SatisfactionRating.rating,
                                      func.count(SatisfactionRating.id)),
                     branch_id, since, officer_id
                     ).group_by(SatisfactionRating.rating).all()
    counts = dict(rows)
    total = sum(counts.values())
    positive = counts.get(4, 0) + counts.get(5, 0)
    return {
        "total": total,
        "average": (round(sum(r * c for r, c in counts.items()) / total, 1)
                    if total else None),
        "positive_pct": round(positive * 100 / total) if total else None,
        "comments": _filtered(db.session.query(func.count(SatisfactionRating.id)),
                              branch_id, since, officer_id
                              ).filter(_has_comment()).scalar() or 0,
        "stars": [{"stars": s, "count": counts.get(s, 0),
                   "pct": round(counts.get(s, 0) * 100 / total) if total else 0}
                  for s in range(5, 0, -1)],
    }


def by_officer(branch_id, since=None):
    """One row per staff member who has been reviewed, most reviewed first."""
    total = func.count(SatisfactionRating.id)
    rows = (_filtered(db.session.query(User, total,
                                       func.avg(SatisfactionRating.rating)),
                      branch_id, since)
            .join(User, QueueToken.served_by == User.id)
            .group_by(User.id)
            .order_by(total.desc(), User.full_name)
            .all())
    return [{"user": u, "total": n, "average": round(float(a), 1)}
            for u, n, a in rows]


def listing(branch_id, since=None, officer_id=None, comments_only=False):
    """Query of reviews, newest first."""
    query = _filtered(SatisfactionRating.query, branch_id, since, officer_id)
    if comments_only:
        query = query.filter(_has_comment())
    token = joinedload(SatisfactionRating.token)
    return (query.options(token.joinedload(QueueToken.served_by_officer),
                          token.joinedload(QueueToken.service_type))
            .order_by(SatisfactionRating.rated_at.desc(),
                      SatisfactionRating.id.desc()))
