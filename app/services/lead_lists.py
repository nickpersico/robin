"""
Rules for Lead Lists, shared by every way of managing them.

Nothing here knows about HTTP: callers pass plain values and turn a
``ValidationError`` into whatever response suits them.
"""
import json
from dataclasses import dataclass, field
from typing import List, Optional

from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import defer, selectinload

from ..extensions import db
from ..models.lead_list import LeadList, STATUS_ACTIVE, STATUS_DELETED, STATUS_PAUSED, TYPE_ONGOING
from ..models.rotation import Rotation
from .assignment_engine import _list_org_id, seed_queue, start_from_now
from .errors import ValidationError
from .groups import list_groups


@dataclass
class LeadListSettings:
    """Everything a person chooses about a Lead List."""
    name: str
    filters: Optional[dict]
    assign_enabled: bool = False
    rotation_id: Optional[str] = None
    custom_field_id: Optional[str] = None
    overwrite_existing: bool = False
    workflow_enabled: bool = False
    workflow_id: Optional[str] = None
    # None means "run as the assigned member", which needs assign_enabled.
    workflow_run_as_user_id: Optional[str] = None


@dataclass
class CloseOptions:
    """What Close offers for a Lead List's settings, as loaded by the caller."""
    custom_fields: List[dict] = field(default_factory=list)
    workflows: List[dict] = field(default_factory=list)
    org_users: List[dict] = field(default_factory=list)


def list_lead_lists(close_org_id: str, newest_first: bool = False) -> List[LeadList]:
    """The org's Lead Lists, by name unless ``newest_first``."""
    order = LeadList.created_at.desc() if newest_first else LeadList.name
    return (
        LeadList.query
        # seeded_lead_ids can hold thousands of IDs that only lead checks need.
        .options(selectinload(LeadList.rotation).selectinload(Rotation.members),
                 defer(LeadList.seeded_lead_ids))
        .filter(LeadList.close_org_id == close_org_id, LeadList.status != STATUS_DELETED)
        .order_by(order).all())


def get_lead_list(close_org_id: str, lead_list_id: str,
                  include_deleted: bool = False) -> Optional[LeadList]:
    """One Lead List, or None if it doesn't exist, was deleted or belongs to another org."""
    lead_list = db.session.get(LeadList, lead_list_id)
    if lead_list is None or _list_org_id(lead_list) != close_org_id:
        return None
    if lead_list.status == STATUS_DELETED and not include_deleted:
        return None
    return lead_list


def parse_filter_json(raw: str) -> dict:
    """Decode pasted filter JSON."""
    if not raw:
        raise ValidationError("A lead filter is required.")
    try:
        filters = json.loads(raw)
    except json.JSONDecodeError:
        raise ValidationError("Lead filter is not valid JSON.") from None
    if not isinstance(filters, dict):
        raise ValidationError("Lead filter must be a JSON object.")
    return filters


def settings_errors(close_org_id: str, settings: LeadListSettings,
                    options: CloseOptions) -> List[str]:
    """Every rule the settings break, apart from the filter itself."""
    errors = []
    if not settings.name:
        errors.append("Lead list name is required.")

    if not (settings.assign_enabled or settings.workflow_enabled):
        errors.append("Enable at least one Action (assign a lead or trigger a workflow).")

    if settings.assign_enabled:
        if not settings.rotation_id:
            errors.append("Select a Group to assign leads to.")
        elif not any(g.id == settings.rotation_id for g in list_groups(close_org_id)):
            errors.append("Selected group is invalid.")
        if not settings.custom_field_id:
            errors.append("Select a custom field for the assignment.")

    if settings.workflow_enabled:
        if not settings.workflow_id:
            errors.append("Select a Workflow to trigger.")
        elif not any(w["id"] == settings.workflow_id for w in options.workflows):
            errors.append("Selected workflow is invalid.")
        run_as = settings.workflow_run_as_user_id
        if run_as:
            if not any(u["id"] == run_as for u in options.org_users):
                errors.append("Selected Run-as user is invalid.")
        elif not settings.assign_enabled:
            errors.append("Pick which Close user the workflow should run as.")

    return errors


def create_lead_list(close_org_id: str, settings: LeadListSettings,
                     options: CloseOptions, start: bool = True) -> LeadList:
    """
    Create a Lead List that acts on leads created from now on, or a paused one
    that waits to be resumed.
    """
    _check(close_org_id, settings, options)
    lead_list = LeadList(
        close_org_id=close_org_id,
        queue_type=TYPE_ONGOING,
        status=STATUS_ACTIVE if start else STATUS_PAUSED,
    )
    _apply(lead_list, settings, options)
    if start:
        start_from_now(lead_list)
    db.session.add(lead_list)
    db.session.commit()
    if start:
        seed_queue(lead_list.id)
    return lead_list


def update_lead_list(lead_list: LeadList, settings: LeadListSettings,
                     options: CloseOptions) -> bool:
    """
    Replace a Lead List's settings. Returns True if the filter changed, in
    which case the list starts again from now.
    """
    _lock(lead_list)
    _check(_list_org_id(lead_list), settings, options)
    # Its Group may be turned off below, and lists are found by organization.
    lead_list.close_org_id = _list_org_id(lead_list)
    filter_changed = json.dumps(settings.filters, sort_keys=True) != json.dumps(
        lead_list.filters_json, sort_keys=True
    )
    _apply(lead_list, settings, options)
    if filter_changed:
        start_from_now(lead_list)
    db.session.commit()
    if filter_changed:
        seed_queue(lead_list.id)
    return filter_changed


def pause_lead_list(lead_list: LeadList) -> None:
    _lock(lead_list)
    if lead_list.status != STATUS_ACTIVE:
        raise ValidationError("Only an active lead list can be paused.")
    lead_list.status = STATUS_PAUSED
    db.session.commit()


def resume_lead_list(lead_list: LeadList) -> None:
    """Resume from now: leads that arrived while paused are not acted on."""
    _lock(lead_list)
    if lead_list.status != STATUS_PAUSED:
        raise ValidationError("Only a paused lead list can be resumed.")
    lead_list.status = STATUS_ACTIVE
    start_from_now(lead_list)
    db.session.commit()
    seed_queue(lead_list.id)


def delete_lead_list(lead_list: LeadList) -> None:
    """Delete a Lead List and its history."""
    db.session.delete(lead_list)
    db.session.commit()


def retire_lead_list(lead_list: LeadList) -> None:
    """Stop and hide a Lead List for good, but keep its history."""
    # Its Group may be deleted later, and history is found by organization.
    lead_list.close_org_id = _list_org_id(lead_list)
    lead_list.status = STATUS_DELETED
    db.session.commit()


def _lock(lead_list: LeadList) -> None:
    """Read it again and hold it until saved, so a deleted list can't come back."""
    try:
        db.session.refresh(lead_list, with_for_update=True)
    except InvalidRequestError:
        raise ValidationError("Someone just deleted this lead list.") from None
    if lead_list.status == STATUS_DELETED:
        raise ValidationError("Someone just deleted this lead list.")


def _check(close_org_id, settings, options):
    errors = settings_errors(close_org_id, settings, options)
    if settings.filters is None:
        errors.append("A lead filter is required.")
    if errors:
        raise ValidationError(*errors)


def _apply(lead_list: LeadList, settings: LeadListSettings, options: CloseOptions):
    """Copy settings onto the row, clearing the fields of any disabled action."""
    assign, workflow = settings.assign_enabled, settings.workflow_enabled
    run_as_id = settings.workflow_run_as_user_id if workflow else None

    lead_list.name = settings.name
    lead_list.filters_json = settings.filters

    lead_list.assign_enabled = assign
    lead_list.rotation_id = settings.rotation_id if assign else None
    lead_list.custom_field_id = settings.custom_field_id if assign else None
    lead_list.custom_field_label = _name_of(options.custom_fields, lead_list.custom_field_id)
    lead_list.overwrite_existing = settings.overwrite_existing if assign else False

    lead_list.workflow_enabled = workflow
    lead_list.workflow_id = settings.workflow_id if workflow else None
    lead_list.workflow_name = _name_of(options.workflows, lead_list.workflow_id)
    lead_list.workflow_run_as_user_id = run_as_id
    lead_list.workflow_run_as_user_name = _user_name(options.org_users, run_as_id)


def _name_of(items: List[dict], item_id: Optional[str]) -> Optional[str]:
    return next((i["name"] for i in items if i["id"] == item_id), None) if item_id else None


def _user_name(org_users: List[dict], user_id: Optional[str]) -> Optional[str]:
    for u in org_users if user_id else ():
        if u["id"] == user_id:
            full_name = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
            return full_name or u.get("email", u["id"])
    return None
