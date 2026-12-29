"""
Activity Log — global view of all lead assignments across groups and lead lists.

Two routes:
  GET /activity      — HTML page shell (filters populated, table empty)
  GET /activity/api  — JSON endpoint for infinite scroll
"""

from datetime import datetime, timedelta

from flask import Blueprint, jsonify, render_template, request
from flask_login import login_required, current_user

from ..models.assignment_log import AssignmentLog
from ..services.activity import activity_item, activity_query, activity_users
from ..services.groups import list_groups
from ..services.lead_lists import list_lead_lists

activity_bp = Blueprint("activity", __name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _requested_dates():
    """Turn the timeframe request params into (start, end), either may be None."""
    timeframe = request.args.get("timeframe", "all")
    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    if timeframe == "today":
        return today, None
    if timeframe == "this_week":
        return today - timedelta(days=today.weekday()), None
    if timeframe == "this_month":
        return today.replace(day=1), None
    if timeframe == "custom":
        date_from = request.args.get("date_from")
        date_to = request.args.get("date_to")
        return (
            datetime.fromisoformat(date_from) if date_from else None,
            # Include the full end day
            datetime.fromisoformat(date_to) + timedelta(days=1) if date_to else None,
        )
    return None, None


def _requested_ids(param):
    """A comma-separated ID param as a list, or None if it's empty."""
    raw = request.args.get(param, "").strip()
    return raw.split(",") if raw else None


# ---------------------------------------------------------------------------
# HTML page
# ---------------------------------------------------------------------------

@activity_bp.route("/activity")
@login_required
def index():
    org_id = current_user.close_org_id

    return render_template(
        "activity/index.html",
        groups=list_groups(org_id),
        lead_lists=list_lead_lists(org_id),
        users=activity_users(org_id),
    )


# ---------------------------------------------------------------------------
# JSON API (infinite scroll)
# ---------------------------------------------------------------------------

@activity_bp.route("/activity/api")
@login_required
def api():
    start, end = _requested_dates()
    query = activity_query(
        current_user.close_org_id,
        start=start,
        end=end,
        group_ids=_requested_ids("group_ids"),
        lead_list_ids=_requested_ids("lead_list_ids"),
        user_ids=_requested_ids("user_ids"),
        search=request.args.get("search", "").strip(),
    )

    # Total count (before pagination)
    total = query.count()

    # Offset-based pagination — simple and reliable even when many records share
    # the same timestamp (common during bulk queue checks).
    offset = request.args.get("offset", 0, type=int)
    limit = request.args.get("limit", 25, type=int)
    limit = min(limit, 100)  # cap

    order = (
        AssignmentLog.assigned_at.asc()
        if request.args.get("sort") == "asc"
        else AssignmentLog.assigned_at.desc()
    )

    rows = query.order_by(order).offset(offset).limit(limit).all()
    has_more = (offset + len(rows)) < total

    return jsonify({
        "items": [activity_item(log) for log in rows],
        "total": total,
        "has_more": has_more,
        "next_offset": offset + len(rows) if has_more else None,
    })
