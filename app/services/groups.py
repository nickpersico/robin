"""
Rules for Groups (Rotations), shared by every way of managing them.

Nothing here knows about HTTP: callers pass plain values and turn a
``ValidationError`` into whatever response suits them.
"""
from typing import List, Optional

from sqlalchemy.orm import selectinload

from ..extensions import db
from ..models.assignment_log import AssignmentLog
from ..models.lead_list import STATUS_DELETED, LeadList
from ..models.rotation import Rotation, RotationMember
from .errors import ValidationError


def list_groups(close_org_id: str, newest_first: bool = False) -> List[Rotation]:
    """The org's Groups, by name unless ``newest_first``."""
    order = Rotation.created_at.desc() if newest_first else Rotation.name
    return (Rotation.query.options(selectinload(Rotation.members))
            .filter_by(close_org_id=close_org_id).order_by(order).all())


def get_group(close_org_id: str, group_id: str) -> Optional[Rotation]:
    """One Group, or None if it doesn't exist or belongs to another org."""
    group = db.session.get(Rotation, group_id)
    if group is None or group.close_org_id != close_org_id:
        return None
    return group


def last_assignment_at(group: Rotation):
    """When any of the Group's Lead Lists last acted on a lead, or None."""
    last_log = (
        AssignmentLog.query
        .join(LeadList, AssignmentLog.queue_id == LeadList.id)
        .filter(LeadList.rotation_id == group.id)
        .order_by(AssignmentLog.assigned_at.desc())
        .first()
    )
    return last_log.assigned_at if last_log else None


def validate_group(name: str, member_ids: List[str]) -> None:
    if not (name or "").strip():
        raise ValidationError("Group name is required.")
    if not member_ids:
        raise ValidationError("Select at least one member.")


def create_group(owner, name: str, description: str,
                 member_ids: List[str], org_users: List[dict]) -> Rotation:
    """
    Create a Group in the owner's org. ``member_ids`` are Close user IDs in
    rotation order; ``org_users`` supplies their names and emails.
    """
    validate_group(name, member_ids)
    group = Rotation(
        name=name.strip(),
        description=(description or "").strip() or None,
        owner_id=owner.id,
        close_org_id=owner.close_org_id,
    )
    db.session.add(group)
    db.session.flush()

    user_lookup = {u["id"]: u for u in org_users}
    for position, close_user_id in enumerate(member_ids):
        db.session.add(_new_member(group, close_user_id, user_lookup, position))

    db.session.commit()
    return group


def update_group(group: Rotation, name: str, description: str,
                 member_ids: List[str], org_users: List[dict]) -> Rotation:
    """Replace a Group's name, description and ordered member list."""
    validate_group(name, member_ids)
    # Wait for a lead check that is saving an assignment, and hold off others.
    db.session.refresh(group, with_for_update=True)
    group.name = name.strip()
    group.description = (description or "").strip() or None

    # Whoever is next stays next. If they are being removed, it's the first
    # person after them who stays.
    turns = [m for m in group.members if m.is_active]
    start = group.current_index % len(turns) if turns else 0
    next_up = next((m.close_user_id for m in turns[start:] + turns[:start]
                    if m.close_user_id in member_ids), None)

    # Diff the submitted member list against the current roster instead of
    # delete-and-recreate. Bulk-deleting RotationMember rows blows up with a
    # foreign-key violation if any of them are referenced by an AssignmentLog
    # (which has rotation_member_id without ON DELETE SET NULL). For removed
    # members we null out that FK first so the Activity Log still reads
    # close_user_name from its denormalised columns and history isn't lost.
    existing = {m.close_user_id: m for m in group.members}
    submitted = set(member_ids)
    user_lookup = {u["id"]: u for u in org_users}

    # 1. Remove members no longer in the submitted list.
    removed = [m for cuid, m in existing.items() if cuid not in submitted]
    if removed:
        AssignmentLog.query.filter(
            AssignmentLog.rotation_member_id.in_([m.id for m in removed])
        ).update({"rotation_member_id": None}, synchronize_session=False)
        for member in removed:
            db.session.delete(member)
        db.session.flush()

    # 2. Update kept members and insert new ones, preserving submitted order.
    for position, close_user_id in enumerate(member_ids):
        member = existing.get(close_user_id)
        if member is None:
            db.session.add(_new_member(group, close_user_id, user_lookup, position))
            continue
        member.position = position
        # Refresh denormalised name/email in case it changed in Close.
        user_info = user_lookup.get(close_user_id)
        if user_info:
            member.close_user_email = user_info.get("email", "") or member.close_user_email
            member.close_user_name = display_name(user_info) or member.close_user_name

    db.session.flush()
    db.session.expire(group, ["members"])
    turns = [m.close_user_id for m in group.members if m.is_active]
    group.current_index = turns.index(next_up) if next_up in turns else 0

    db.session.commit()
    return group


def delete_group(group: Rotation) -> None:
    """Delete a Group along with its Lead Lists and their history."""
    db.session.refresh(group, with_for_update=True)
    # Lists that were already deleted but kept for their history stay, and so
    # does history that mentions these members in lists that left this Group.
    group.lead_lists.filter(LeadList.status == STATUS_DELETED).update(
        {"rotation_id": None}, synchronize_session="fetch")
    AssignmentLog.query.filter(
        AssignmentLog.rotation_member_id.in_([m.id for m in group.members])
    ).update({"rotation_member_id": None}, synchronize_session=False)
    db.session.delete(group)
    db.session.commit()


def display_name(user_info: dict) -> str:
    parts = [user_info.get("first_name", ""), user_info.get("last_name", "")]
    name = " ".join(p for p in parts if p).strip()
    return name or user_info.get("email", user_info.get("id", "Unknown"))


def _new_member(group, close_user_id, user_lookup, position) -> RotationMember:
    user_info = user_lookup.get(close_user_id, {})
    return RotationMember(
        rotation_id=group.id,
        close_user_id=close_user_id,
        close_user_email=user_info.get("email", ""),
        close_user_name=display_name(user_info),
        position=position,
    )
