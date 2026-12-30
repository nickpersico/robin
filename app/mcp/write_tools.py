"""
MCP tools that change Groups and Lead Lists.

They follow the same rules as Robin's website, through app/services/, and are
stricter in two places because an AI app is acting for someone: a Group in use
can't be deleted, and a deleted Lead List keeps its history. Asking for the same
thing twice is safe, since apps retry when they don't hear back.

Each tool gets what it needs from Close first, then locks the row it changes and
reads it again, so two changes at once can't undo each other.
"""
from typing import Annotated, Optional

from flask import current_app, g
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import InvalidRequestError

from ..extensions import db
from ..models.lead_list import STATUS_ACTIVE, STATUS_DELETED, STATUS_PAUSED
from ..services import filter_preview, groups, lead_lists
from .read_tools import (
    Filters, GroupId, LeadListId, SmartViewId, _group, _lead_list, _utc, describe_filter, get_group, get_lead_list,
)
from .runner import ToolRefused, add_tool, check_still_allowed, close_client, user

ASSIGNED_PERSON = "assigned_person"
FROM_NOW = "It only acts on leads created from now on."

PersonId = Annotated[str, Field(pattern="^user_", description="Close user ID, which starts with user_.")]
People = Annotated[Optional[list[PersonId]], Field(max_length=500)]
Description = Annotated[Optional[str], Field(max_length=5000, description="What the Group is for.")]
AllowEveryLead = Annotated[bool, Field(description=(
    "Set to true only if the person said the list should act on every new lead."))]


class _Settings(BaseModel):
    # An unknown setting is refused, so a misspelled one isn't silently dropped.
    model_config = ConfigDict(extra="forbid")


_OTHERWISE = "If false, those leads are skipped completely, and don't get the Workflow either."


class AssignLead(_Settings):
    group_id: GroupId
    field_id: str = Field(description=(
        "The lead Custom Field that holds the assigned person. From list_close_options, kind assignment_fields."))
    replaces_existing_assignee: bool = Field(False, description=(
        "Whether to assign leads whose field already names someone, replacing them. " + _OTHERWISE))


class AssignLeadChange(_Settings):
    group_id: Optional[str] = Field(None, description="Group ID, from list_groups.")
    field_id: Optional[str] = Field(None, description="From list_close_options, kind assignment_fields.")
    replaces_existing_assignee: Optional[bool] = Field(None, description=(
        "Whether to assign leads whose field already names someone, replacing them. " + _OTHERWISE))


_RUNS_AS = (f"Who the Workflow runs as: a Close user ID, or \"{ASSIGNED_PERSON}\" for whoever "
            "the lead is assigned to, which needs assign_lead. "
            "They need an email account connected in Close, or the Workflow can't start.")


class TriggerWorkflow(_Settings):
    workflow_id: str = Field(description="From list_close_options, kind workflows.")
    runs_as: str = Field(description=_RUNS_AS)


class TriggerWorkflowChange(_Settings):
    workflow_id: Optional[str] = Field(None, description="From list_close_options, kind workflows.")
    runs_as: Optional[str] = Field(None, description=_RUNS_AS)


def add_write_tools(server, app):
    def add(fn, title, **kwargs):
        add_tool(server, app, fn, title, changes=True, **kwargs)
    add(create_group, "Create Group")
    add(update_group, "Update Group", record="group_id", destructive=True)
    add(delete_group, "Delete Group", record="group_id", destructive=True)
    add(create_lead_list, "Create Lead List", reaches_leads=True)
    add(update_lead_list, "Update Lead List", record="lead_list_id", reaches_leads=True, destructive=True)
    add(pause_lead_list, "Pause Lead List", record="lead_list_id")
    add(resume_lead_list, "Resume Lead List", record="lead_list_id", reaches_leads=True)
    add(check_lead_list_now, "Check Lead List now", record="lead_list_id", reaches_leads=True)
    add(delete_lead_list, "Delete Lead List", record="lead_list_id", destructive=True)


# ── Groups ───────────────────────────────────────────────────────────────────

def create_group(
    name: Annotated[str, Field(max_length=255, description="The Group's name.")],
    member_ids: Annotated[list[PersonId], Field(min_length=1, max_length=500, description=(
        "Close user IDs in turn order, from list_close_options with kind teammates."))],
    description: Description = None,
) -> dict:
    """
    Create a Group, an ordered list of teammates who take turns getting leads.
    It does nothing until a Lead List uses it. If a Group with this name already
    exists, nothing is created and that Group is returned.
    """
    name = _name(name)
    existing = _same_name(groups.list_groups(user().close_org_id), name)
    if not existing:
        people = close_client().get_active_org_members()
        member_ids = list(dict.fromkeys(member_ids))
        _check_people(member_ids, people)
        _one_create_at_a_time()
        existing = _same_name(groups.list_groups(user().close_org_id), name)
    if existing:
        return _group_result(existing.id, False, (
            "A Group with this name already exists, so nothing was created or changed. "
            "Use update_group to change it, or choose another name."))
    group = groups.create_group(user(), name, description, member_ids, people)
    g.mcp_created = group.id
    return _group_result(group.id, True, "Created the Group. No Lead List uses it yet.")


def update_group(
    group_id: GroupId,
    name: Annotated[Optional[str], Field(max_length=255, description="New name.")] = None,
    description: Annotated[Optional[str], Field(
        max_length=5000, description="New description. Send an empty one to clear it.")] = None,
    add_member_ids: Annotated[People, Field(description=(
        "Close user IDs to add at the end, from list_close_options with kind teammates."))] = None,
    remove_member_ids: Annotated[People, Field(description="Close user IDs to take out.")] = None,
    member_order: Annotated[People, Field(description=(
        "Every member's Close user ID in the new turn order, including anyone being added."))] = None,
) -> dict:
    """
    Change a Group. Send only what should change: the rest stays as it is. The
    change applies to every Lead List that uses the Group. Whoever is next up
    stays next, unless they are taken out. Leads people already have stay theirs.
    """
    if all(v is None for v in (name, description, add_member_ids, remove_member_ids, member_order)):
        raise ToolRefused("Say what to change.")
    name = _name(name) if name is not None else None
    add, remove = list(dict.fromkeys(add_member_ids or [])), set(remove_member_ids or [])
    if remove.intersection(add):
        raise ToolRefused("The same person can't be both added and taken out.")
    _group(group_id)
    people = close_client().get_active_org_members() if add else []

    group = _locked(_group(group_id))
    current = {m.close_user_id: m.close_user_name for m in group.members}
    new = [i for i in add if i not in current]
    _check_people(new, people)
    members = [i for i in current if i not in remove] + new
    if not members:
        raise ToolRefused("That would leave the Group empty. Keep at least one member.")
    if member_order is not None:
        if sorted(member_order) != sorted(members):
            raise ToolRefused("member_order must name each member once, and nobody else. "
                              f"After this change the members are: {', '.join(members)}.")
        members = member_order
    if name and name != group.name:
        others = [other for other in groups.list_groups(user().close_org_id) if other.id != group.id]
        if _same_name(others, name):
            raise ToolRefused("Another Group already has that name. Choose a different one.")

    said = []
    if name and name != group.name:
        said.append(f"Renamed it to \"{name}\".")
    if description is not None and description.strip() != (group.description or ""):
        said.append("Changed the description.")
    if new:
        said.append(f"Added {_count(new, 'member')}.")
    gone = remove.intersection(current)
    if gone:
        said.append(f"Took out {_count(gone, 'member')}. Leads they already have stay theirs.")
    if [i for i in members if i in current] != [i for i in current if i not in gone]:
        said.append("Changed the turn order.")
    strangers = [i for i in remove_member_ids or [] if i not in current]
    note = f" Not in this Group, so not taken out: {', '.join(strangers)}." if strangers else ""
    if not said:
        return _group_result(group.id, False, "It was already like that, so nothing changed." + note)
    groups.update_group(
        group, name or group.name, group.description if description is None else description, members, people)
    return _group_result(group.id, True, " ".join(said) + note)


def delete_group(group_id: GroupId) -> dict:
    """
    Delete a Group for good. Only works if no Lead List uses it, including paused
    ones. Leads people already have stay theirs, and the Activity Log is kept.
    """
    group = _locked(_group(group_id))
    # A new Lead List can't start using a locked Group, so this stays true.
    using = group.current_lead_lists.all()
    if using:
        names = ", ".join(f"\"{ll.name}\" ({ll.id})" for ll in using[:10])
        raise ToolRefused(f"This Group is still used by {_count(using, 'Lead List')}: {names}. "
                          "Change them to another Group or delete them first, if the person agrees.")
    name = group.name
    groups.delete_group(group)
    return {"changed": True, "what_happened": f"Deleted the Group \"{name}\"."}


def _check_people(ids, people):
    active = {p["id"] for p in people}
    unknown = [i for i in ids if i not in active]
    if unknown:
        raise ToolRefused(f"{', '.join(unknown)}: not an active Close user in this organization. "
                          "Use list_close_options with kind teammates to find people.")


def _group_result(group_id, changed, what_happened):
    return {"changed": changed, "what_happened": what_happened, "group": get_group(group_id)}


# ── Lead Lists ───────────────────────────────────────────────────────────────

def create_lead_list(
    name: Annotated[str, Field(max_length=255, description="The Lead List's name.")],
    start_now: Annotated[bool, Field(description=(
        "true to start acting on new leads right away, false to create it paused. "
        "Ask the person if they didn't say."))],
    filters: Filters = None,
    smart_view_id: SmartViewId = None,
    assign_lead: Annotated[Optional[AssignLead], Field(
        description="Assign each new lead to the next person in a Group.")] = None,
    trigger_workflow: Annotated[Optional[TriggerWorkflow], Field(
        description="Trigger a Close Workflow for each new lead's first contact.")] = None,
    allow_every_lead: AllowEveryLead = False,
) -> dict:
    """
    Create a Lead List, which watches Close for new leads that match a filter and
    acts on each one. Needs a filter or Smart View, and assign_lead,
    trigger_workflow or both. Use preview_lead_filter first and check it with the
    person. It never acts on leads that existed before it started. If a Lead List
    with this name already exists, nothing is created and that one is returned.
    """
    name, org_id = _name(name), user().close_org_id
    if existing := _same_name(lead_lists.list_lead_lists(org_id), name):
        return _already_exists(existing)
    settings = lead_lists.LeadListSettings(name=name, filters=None)
    _apply_actions(settings, assign_lead, trigger_workflow)
    close = close_client()
    options = _close_options(close, settings)
    settings.filters, facts = _checked_filter(close, filters, smart_view_id, allow_every_lead)

    _one_create_at_a_time()
    if existing := _same_name(lead_lists.list_lead_lists(org_id), name):
        return _already_exists(existing)
    created = lead_lists.create_lead_list(org_id, settings, options, start=start_now)
    g.mcp_created = created.id
    return _list_result(created.id, True, (
        f"Created the Lead List and started it. {FROM_NOW}" if start_now
        else "Created the Lead List, paused. It does nothing until resume_lead_list starts it.")
        + _filter_warning(facts), facts)


def update_lead_list(
    lead_list_id: LeadListId,
    name: Annotated[Optional[str], Field(max_length=255, description="New name.")] = None,
    filters: Filters = None,
    smart_view_id: SmartViewId = None,
    assign_lead: Annotated[Optional[AssignLeadChange], Field(description=(
        "Turn on assigning leads, which needs group_id and field_id, or change only the settings sent."))] = None,
    stop_assigning: Annotated[bool, Field(description="Set to true to turn off assigning leads.")] = False,
    trigger_workflow: Annotated[Optional[TriggerWorkflowChange], Field(description=(
        "Turn on triggering a Workflow, which needs workflow_id and runs_as, or change only the settings sent."))] = None,
    stop_workflow: Annotated[bool, Field(description="Set to true to turn off triggering a Workflow.")] = False,
    allow_every_lead: AllowEveryLead = False,
) -> dict:
    """
    Change a Lead List. Send only what should change: the rest stays as it is. A
    new filter replaces the whole old one and starts the list again from now, so
    leads created earlier aren't acted on. Use preview_lead_filter first.
    To pause or resume a list, use those tools instead.
    """
    new_filter = filters is not None or bool(smart_view_id)
    if name is None and not (new_filter or assign_lead or stop_assigning or trigger_workflow or stop_workflow):
        raise ToolRefused("Say what to change.")
    if (assign_lead and stop_assigning) or (trigger_workflow and stop_workflow):
        raise ToolRefused("An action can't be both changed and turned off.")

    def changed_settings(ll):
        settings = _settings_of(ll)
        settings.name = _name(name) if name is not None else ll.name
        if stop_assigning:
            settings.assign_enabled = False
        if stop_workflow:
            settings.workflow_enabled = False
        _apply_actions(settings, assign_lead, trigger_workflow)
        return settings

    close = close_client()
    ll = _lead_list(lead_list_id)
    seen = _settings_of(ll)
    try:
        options = _close_options(close, changed_settings(ll))
    except ToolRefused as e:
        raise ToolRefused(f"{e} If you didn't send that setting, it is one the Lead List already has and must be "
                          "replaced or turned off (stop_assigning or stop_workflow) before anything else.") from e
    query, facts = _checked_filter(close, filters, smart_view_id, allow_every_lead) if new_filter else (None, None)

    ll = _locked(_lead_list(lead_list_id))
    before, settings = _settings_of(ll), changed_settings(ll)
    if before != seen:
        raise ToolRefused("Someone else just changed this Lead List, so nothing was saved. "
                          "Look at it with get_lead_list, then try again.")
    settings.filters = query if new_filter else ll.filters_json
    if settings.name != ll.name:
        others = [o for o in lead_lists.list_lead_lists(user().close_org_id) if o.id != ll.id]
        if _same_name(others, settings.name):
            raise ToolRefused("Another Lead List already has that name. Choose a different one.")
    if settings == before:
        return _list_result(ll.id, False, "It was already like that, so nothing changed.", facts)
    restarted = lead_lists.update_lead_list(ll, settings, options)
    said = "Saved the changes."
    if restarted and ll.status == STATUS_ACTIVE:
        said += f" The filter changed, so the list started again. {FROM_NOW}"
    elif ll.status == STATUS_ACTIVE:
        said += " They apply from the next check, within 5 minutes."
    else:
        said += " The list isn't running, so it does nothing until resume_lead_list starts it."
    return _list_result(ll.id, True, said + _filter_warning(facts), facts)


def pause_lead_list(lead_list_id: LeadListId) -> dict:
    """
    Pause a Lead List, so it stops acting on new leads. Leads created while it is
    paused are never acted on, even after it resumes.
    """
    ll = _locked(_lead_list(lead_list_id))
    if ll.status == STATUS_PAUSED:
        return _list_result(ll.id, False, "It was already paused, so nothing changed.")
    lead_lists.pause_lead_list(ll)
    return _list_result(ll.id, True, "Paused it. If a check was running, it stops after the lead it is on.")


def resume_lead_list(lead_list_id: LeadListId) -> dict:
    """
    Start a paused Lead List again, from now. Leads it hadn't handled yet, such as
    those created while it was paused, are never acted on. Tell the person which
    dates that covers, so they can assign those leads another way.
    """
    ll = _locked(_lead_list(lead_list_id))
    if ll.status == STATUS_ACTIVE:
        return _list_result(ll.id, False, "It was already active, so nothing changed.")
    handled_until = ll.last_checked_at
    lead_lists.resume_lead_list(ll)
    said = f"Resumed it. {FROM_NOW}"
    if handled_until:
        said += (f" It won't act on leads created between {_utc(handled_until)} and {_utc(ll.acts_from)} "
                 "that it hadn't handled.")
    return _list_result(ll.id, True, said)


def check_lead_list_now(lead_list_id: LeadListId) -> dict:
    """
    Check an active Lead List for new leads now, instead of waiting up to 5
    minutes for its next regular check. The check runs in the background, so look
    at search_activity after a minute to see what it did.
    """
    ll = _lead_list(lead_list_id)
    if ll.status != STATUS_ACTIVE:
        raise ToolRefused(f"Only an active Lead List can be checked, and this one is {ll.status}." + (
            " Use resume_lead_list to start it, if the person wants that." if ll.status == STATUS_PAUSED else ""))
    request_check = current_app.extensions.get("request_check")
    if request_check is None:
        raise ToolRefused("Robin can't start a check right now.")
    request_check(ll.id)
    return {"changed": True, "what_happened": (
        "Asked for a check, which runs in the background. Look at search_activity in a minute to see "
        "what it did. If the list was already being checked, that check is the one that counts.")}


def delete_lead_list(lead_list_id: LeadListId) -> dict:
    """
    Delete a Lead List. It stops for good and disappears from Robin, and can't be
    brought back. Its Activity Log entries are kept, and leads it already assigned
    stay as they are. To stop it for a while instead, use pause_lead_list.
    """
    ll = _locked(_lead_list(lead_list_id, include_deleted=True), include_deleted=True)
    if ll.status == STATUS_DELETED:
        return {"changed": False, "what_happened": "It was already deleted, so nothing changed."}
    lead_lists.retire_lead_list(ll)
    return {"changed": True, "what_happened": (
        f"Deleted the Lead List \"{ll.name}\". Its Activity Log entries are kept. "
        "If a check was running, it stops after the lead it is on.")}


def _settings_of(ll):
    return lead_lists.LeadListSettings(
        name=ll.name, filters=ll.filters_json,
        assign_enabled=ll.assign_enabled, rotation_id=ll.rotation_id, custom_field_id=ll.custom_field_id,
        overwrite_existing=ll.overwrite_existing,
        workflow_enabled=ll.workflow_enabled, workflow_id=ll.workflow_id,
        workflow_run_as_user_id=ll.workflow_run_as_user_id)


def _apply_actions(settings, assign, workflow):
    """Put the actions that were sent onto the settings, and check they are complete."""
    if assign:
        settings.assign_enabled = True
        if assign.group_id is not None:
            settings.rotation_id = assign.group_id
        if assign.field_id is not None:
            settings.custom_field_id = assign.field_id
        if assign.replaces_existing_assignee is not None:
            settings.overwrite_existing = assign.replaces_existing_assignee
        if not (settings.rotation_id and settings.custom_field_id):
            raise ToolRefused("Assigning leads needs both a group_id and a field_id.")
    if workflow:
        if not settings.workflow_enabled and not (workflow.workflow_id and workflow.runs_as):
            raise ToolRefused("Triggering a Workflow needs both a workflow_id and runs_as.")
        settings.workflow_enabled = True
        settings.workflow_id = workflow.workflow_id or settings.workflow_id
        if workflow.runs_as:
            settings.workflow_run_as_user_id = None if workflow.runs_as == ASSIGNED_PERSON else workflow.runs_as
    if not (settings.assign_enabled or settings.workflow_enabled):
        raise ToolRefused("A Lead List needs assign_lead, trigger_workflow or both.")
    if settings.workflow_enabled and not settings.assign_enabled and not settings.workflow_run_as_user_id:
        raise ToolRefused("Without assigning leads there is no assigned person, so set runs_as to the Close "
                          "user ID the Workflow should run as.")


def _close_options(close, settings):
    """Load only what these settings use, and check that Close still offers it."""
    options = lead_lists.CloseOptions()
    if settings.assign_enabled:
        _group(settings.rotation_id)
        options.custom_fields = close.get_user_custom_fields()
        _check_offered(options.custom_fields, settings.custom_field_id, "assignment field", "assignment_fields")
    if settings.workflow_enabled:
        options.workflows = close.get_workflows()
        _check_offered(options.workflows, settings.workflow_id, "active Workflow", "workflows")
        if settings.workflow_run_as_user_id:
            options.org_users = close.get_active_org_members()
            _check_people([settings.workflow_run_as_user_id], options.org_users)
    return options


def _check_offered(offered, wanted, what, kind):
    if not any(o["id"] == wanted for o in offered):
        raise ToolRefused(f"{wanted}: Close has no {what} with that ID that Robin can use. "
                          f"Use list_close_options with kind {kind} to find it.")


def _checked_filter(close, filters, smart_view_id, allow_every_lead):
    """The filter ready to save, and what it matches. Refuses one that matches every lead by accident."""
    query, notes = filter_preview.load_filter(close, filters, smart_view_id)
    facts = describe_filter(close, query, notes)
    if facts["matches_every_lead"] and not allow_every_lead:
        raise ToolRefused("This filter matches every lead in the organization, so nothing was saved. Check it with "
                          "the person. If they do want every new lead, send allow_every_lead as true.")
    return query, facts


def _filter_warning(facts):
    if not facts or not facts["parts_that_exclude_nothing"]:
        return ""
    return (" Warning: some parts of the filter match every lead when used alone, so it may act on more leads than "
            f"the person expects: {'; '.join(facts['parts_that_exclude_nothing'])}. Tell the person.")


def _already_exists(ll):
    return _list_result(ll.id, False, (
        "A Lead List with this name already exists, so nothing was created or changed. Compare its setup "
        "with what the person wants. Use update_lead_list to change it, or choose another name."))


def _list_result(lead_list_id, changed, what_happened, facts=None):
    result = {"changed": changed, "what_happened": what_happened, "lead_list": get_lead_list(lead_list_id)}
    if facts:
        result["filter_check"] = facts
    return result


# ── Helpers ──────────────────────────────────────────────────────────────────

def _name(name):
    name = name.strip()
    if not name:
        raise ToolRefused("The name can't be empty.")
    return name


def _same_name(items, name):
    return next((i for i in items if i.name.strip().casefold() == name.casefold()), None)


def _count(items, what):
    return f"{len(items)} {what}{'' if len(items) == 1 else 's'}"


def _locked(row, include_deleted=False):
    """Lock a row until the change is saved, with everything about it read again."""
    db.session.expire_all()
    try:
        db.session.refresh(row, with_for_update=True)
    except InvalidRequestError:
        raise ToolRefused("Someone just deleted that.") from None
    if not include_deleted and getattr(row, "status", None) == STATUS_DELETED:
        raise ToolRefused("Someone just deleted that.")
    check_still_allowed()
    return row


def _one_create_at_a_time():
    """
    Hold other creates in this organization until this one is saved, so an app
    that sends the same request twice doesn't get two copies.
    """
    db.session.rollback()  # so what is read next is up to date
    if db.engine.dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                           {"key": f"robin:create:{user().close_org_id}"})
    check_still_allowed()
