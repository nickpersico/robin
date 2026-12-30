"""
Reading the Activity Log, shared by every way of viewing it.

Nothing here knows about HTTP: callers pass plain values.
"""
from datetime import datetime
from typing import List, Optional

from ..extensions import db
from ..models.assignment_log import AssignmentLog
from ..models.lead_list import STATUS_DELETED, LeadList
from ..models.rotation import Rotation


def activity_query(
    close_org_id: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    group_ids: Optional[List[str]] = None,
    lead_list_ids: Optional[List[str]] = None,
    user_ids: Optional[List[str]] = None,
    search: Optional[str] = None,
):
    """
    The org's Activity Log entries that match every filter given, unordered.
    ``start`` is inclusive and ``end`` is exclusive, both naive UTC. ``search``
    matches part of a lead's name or its exact Close ID.

    Outer-joins Rotation because workflow-only Lead Lists have no rotation —
    we don't want to drop those rows. Org scoping comes from LeadList.close_org_id
    (backfilled from rotations.close_org_id for legacy rows).
    """
    query = (
        AssignmentLog.query
        .join(LeadList, AssignmentLog.queue_id == LeadList.id)
        .outerjoin(Rotation, LeadList.rotation_id == Rotation.id)
        .filter(LeadList.close_org_id == close_org_id)
    )
    if start:
        query = query.filter(AssignmentLog.assigned_at >= start)
    if end:
        query = query.filter(AssignmentLog.assigned_at < end)
    if group_ids:
        query = query.filter(Rotation.id.in_(group_ids))
    if lead_list_ids:
        query = query.filter(LeadList.id.in_(lead_list_ids))
    if user_ids:
        query = query.filter(AssignmentLog.close_user_id.in_(user_ids))
    if search:
        query = query.filter(
            db.or_(
                AssignmentLog.close_lead_name.icontains(search, autoescape=True),
                AssignmentLog.close_lead_id == search,
            )
        )
    return query


def activity_users(close_org_id: str):
    """(close_user_id, close_user_name) for everyone who has been assigned a lead."""
    return (
        db.session.query(AssignmentLog.close_user_id, AssignmentLog.close_user_name)
        .join(LeadList, AssignmentLog.queue_id == LeadList.id)
        .filter(LeadList.close_org_id == close_org_id)
        .filter(AssignmentLog.close_user_id.isnot(None))
        .distinct()
        .order_by(AssignmentLog.close_user_name)
        .all()
    )


def activity_item(log: AssignmentLog) -> dict:
    """One Activity Log entry as plain data."""
    lead_list = log.lead_list
    group = lead_list.rotation
    return {
        "id": log.id,
        "assigned_at": log.assigned_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_lead_id": log.close_lead_id,
        "close_lead_name": log.close_lead_name or log.close_lead_id,
        "close_user_name": (log.close_user_name or log.close_user_id) if log.close_user_id else None,
        "queue_name": lead_list.name,
        "queue_id": lead_list.id,
        "queue_deleted": lead_list.status == STATUS_DELETED,
        "rotation_name": group.name if group else None,
        "rotation_id": group.id if group else None,
        "workflow_name": log.workflow_name,
        "workflow_id": log.workflow_id,
        "workflow_subscription_id": log.workflow_subscription_id,
    }
