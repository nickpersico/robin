"""
MCP tools that look things up and change nothing.

Each docstring and argument description is read by the AI app, so it says when
to use the tool and what comes back. Every lookup is limited to the signed-in
person's organization by the shared functions in app/services/.
"""
import base64
import binascii
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal, Optional, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app
from pydantic import Field
from sqlalchemy import and_, func, or_

from ..extensions import db
from ..models.assignment_log import AssignmentLog
from ..models.lead_list import STATUS_ACTIVE, STATUS_DELETED, LeadList
from ..models.rotation import Rotation
from ..services import activity, filter_preview, groups, lead_filters, lead_lists, oauth
from ..services.close_api import CloseAPIError
from .runner import ToolRefused, add_tool, close_client, close_problem, grant, user

# Checks run every 5 minutes. ``last_checked_at`` is how far a list has got, not
# when it last ran: one lead that keeps failing holds it back for up to 6 hours.
LATE_CHECK = timedelta(minutes=15)
MAX_RANGE_DAYS = 366
MAX_LISTED = 200

GroupId = Annotated[str, Field(description="Group ID, from list_groups.")]
LeadListId = Annotated[str, Field(description="Lead List ID, from list_lead_lists.")]
Search = Annotated[Optional[str], Field(description="Part of the name to look for.")]
StartDate = Annotated[Optional[date], Field(description="First day to include, as YYYY-MM-DD.")]
EndDate = Annotated[Optional[date], Field(description="Last day to include, as YYYY-MM-DD.")]
TimeZone = Annotated[str, Field(
    description="The person's IANA time zone, such as America/New_York. Decides where days start and end.")]
OnlyGroup = Annotated[Optional[str], Field(description="Only this Group ID.")]
OnlyLeadList = Annotated[Optional[str], Field(description="Only this Lead List ID.")]
OnlyPerson = Annotated[Optional[str], Field(
    description="Only leads assigned to this Close user ID, which starts with user_. "
                "Find it with get_group, list_close_options or summarize_activity by person.")]


def add_read_tools(server, app):
    add_tool(server, app, get_robin_status, "Get Robin status")
    add_tool(server, app, list_groups, "List Groups")
    add_tool(server, app, get_group, "Get Group", record="group_id")
    add_tool(server, app, list_lead_lists, "List Lead Lists")
    add_tool(server, app, get_lead_list, "Get Lead List", record="lead_list_id")
    add_tool(server, app, list_close_options, "List Close options")
    add_tool(server, app, preview_lead_filter, "Preview lead filter")
    add_tool(server, app, search_activity, "Search activity")
    add_tool(server, app, summarize_activity, "Summarize activity")


# ── Status ───────────────────────────────────────────────────────────────────

def get_robin_status() -> dict:
    """
    Check whether Robin is working, who is signed in and what they may do.
    Use it first when someone asks "is Robin working?" or reports a problem.
    Returns the person, their access, their own Close connection, how up to date
    the Lead Lists are, and any that need attention. Lead checks may use a
    teammate's Close connection, so theirs can work when this person's doesn't.
    """
    me, now = user(), datetime.utcnow()
    all_lists = lead_lists.list_lead_lists(me.close_org_id)
    checked = [ll.last_checked_at for ll in all_lists if ll.last_checked_at]
    attention = [
        {"id": ll.id, "name": ll.name, "problems": problems}
        for ll in all_lists if (problems := _list_problems(ll, now))
    ]
    try:
        close_client().get_me()
        own_connection = "working"
    except CloseAPIError as e:
        own_connection = "not working: " + close_problem(e)
    return {
        "person": {"name": me.full_name, "email": me.email, "organization": me.org_name,
                   "role": me.role, "status": me.status},
        "access": {
            "granted": "read, write and delete" if grant().includes_write else "read only",
            "can_make_changes_now": grant().can_write and current_app.config["MCP_WRITES_ENABLED"],
        },
        "close_connection": own_connection,
        "lead_checks": {
            "how_often": "every 5 minutes",
            "most_up_to_date_list_as_of": _utc(max(checked, default=None)),
        },
        "lead_lists": {"total": len(all_lists),
                       "active": sum(ll.status == STATUS_ACTIVE for ll in all_lists)},
        "needs_attention": attention,
    }


def _list_problems(lead_list, now):
    if lead_list.status != STATUS_ACTIVE:
        return []
    problems = []
    if not lead_list.is_configured:
        problems.append("Its setup is incomplete, so it may not work.")
    if lead_list.assign_enabled and lead_list.rotation and lead_list.rotation.next_member() is None:
        problems.append("Its Group has no active members, so no leads are assigned.")
    if (lead_list.last_checked_at or lead_list.created_at) < now - LATE_CHECK:
        problems.append("It is more than 15 minutes behind. It may be catching up on many leads, "
                        "retrying a lead whose action failed, or unable to reach Close. "
                        "New leads may still be handled, so check search_activity.")
    return problems


# ── Groups ───────────────────────────────────────────────────────────────────

def list_groups(search: Search = None) -> dict:
    """
    List the Groups in this organization, by name. Use it to find a Group's ID.
    Returns each Group's member count, Lead List count and last assignment.
    """
    found = _named(groups.list_groups(user().close_org_id), search)
    lists, last = _group_facts([g.id for g in found])
    return _capped("groups", [{
        "id": g.id,
        "name": g.name,
        "description": g.description,
        "members": len(g.members),
        "active_members": sum(m.is_active for m in g.members),
        "lead_lists": lists.get(g.id, 0),
        "last_activity_at": _utc(last.get(g.id)),
    } for g in found])


def _group_facts(group_ids):
    """({group: number of Lead Lists}, {group: last activity}) in two queries."""
    lists = dict(
        db.session.query(LeadList.rotation_id, func.count(LeadList.id))
        .filter(LeadList.rotation_id.in_(group_ids), LeadList.status != STATUS_DELETED)
        .group_by(LeadList.rotation_id).all())
    last = dict(
        db.session.query(LeadList.rotation_id, func.max(AssignmentLog.assigned_at))
        .join(AssignmentLog, AssignmentLog.queue_id == LeadList.id)
        .filter(LeadList.rotation_id.in_(group_ids)).group_by(LeadList.rotation_id).all())
    return lists, last


def get_group(group_id: GroupId) -> dict:
    """
    Get one Group: its members in turn order, who is next up, and the Lead Lists
    that use it. leads_since_added counts from when a member was last added, so
    use summarize_activity to compare people fairly over the same dates.
    Inactive members are deactivated in Close, so Robin skips them. That and
    next_up are as of the last lead check.
    """
    group = _group(group_id)
    counts = dict(
        db.session.query(AssignmentLog.rotation_member_id, func.count(AssignmentLog.id))
        .filter(AssignmentLog.rotation_member_id.in_([m.id for m in group.members]))
        .group_by(AssignmentLog.rotation_member_id).all())
    up = group.next_member()
    return {
        "id": group.id,
        "name": group.name,
        "description": group.description,
        "url": f"{oauth.issuer()}/groups/{group.id}",
        "next_up": {"close_user_id": up.close_user_id, "name": up.close_user_name} if up else None,
        "members": [{
            "close_user_id": m.close_user_id,
            "name": m.close_user_name,
            "active": m.is_active,
            "leads_since_added": counts.get(m.id, 0),
        } for m in group.members],
        "lead_lists": [{"id": ll.id, "name": ll.name, "status": ll.status}
                       for ll in group.current_lead_lists.order_by(LeadList.name)],
        "last_activity_at": _utc(groups.last_assignment_at(group)),
    }


def _group(group_id):
    group = groups.get_group(user().close_org_id, group_id)
    if group is None:
        raise ToolRefused("There is no Group with that ID. Use list_groups to find it.")
    return group


# ── Lead Lists ───────────────────────────────────────────────────────────────

def list_lead_lists(
    search: Search = None,
    status: Annotated[Optional[Literal["active", "paused"]], Field(
        description="Only lists with this status.")] = None,
    group_id: OnlyGroup = None,
) -> dict:
    """
    List the Lead Lists in this organization, by name. Use it to find a Lead
    List's ID or see which lists use a Group. Returns each list's status,
    actions and Group. Robin has dealt with leads created up to up_to_date_as_of.
    It never acts on leads created before the list last started.
    """
    if group_id:
        _group(group_id)
    found = [
        ll for ll in _named(lead_lists.list_lead_lists(user().close_org_id), search)
        if (not status or ll.status == status) and (not group_id or ll.rotation_id == group_id)
    ]
    return _capped("lead_lists", [{
        "id": ll.id,
        "name": ll.name,
        "status": ll.status,
        "actions": _actions(ll),
        "up_to_date_as_of": _utc(ll.last_checked_at),
    } for ll in found])


def get_lead_list(lead_list_id: LeadListId) -> dict:
    """
    Get one Lead List's full setup: its lead filter, actions and status. The
    filter is in the format of Close's search API. Robin has
    dealt with leads created from started_at up to up_to_date_as_of. It never acts
    on earlier ones, such as those created while the list was paused. started_at
    is empty if it isn't known.
    """
    ll = _lead_list(lead_list_id)
    return {
        "id": ll.id,
        "name": ll.name,
        "url": f"{oauth.issuer()}/lead-lists/{ll.id}",
        "status": ll.status,
        "actions": _actions(ll),
        "filter": ll.filters_json,
        "started_at": _utc(ll.acts_from),
        "up_to_date_as_of": _utc(ll.last_checked_at),
        "created_at": _utc(ll.created_at),
        "problems": _list_problems(ll, datetime.utcnow()),
    }


def _lead_list(lead_list_id, include_deleted=False):
    found = lead_lists.get_lead_list(user().close_org_id, lead_list_id, include_deleted)
    if found is None:
        raise ToolRefused("There is no Lead List with that ID. Use list_lead_lists to find it.")
    return found


def _actions(ll):
    actions = {}
    if ll.assign_enabled:
        actions["assign_lead"] = {
            "group": {"id": ll.rotation_id, "name": ll.rotation.name} if ll.rotation else None,
            "field": {"id": ll.custom_field_id, "name": ll.custom_field_label},
            "replaces_existing_assignee": ll.overwrite_existing,
        }
    if ll.workflow_enabled:
        actions["trigger_workflow"] = {
            "workflow": {"id": ll.workflow_id, "name": ll.workflow_name},
            "runs_as": ({"close_user_id": ll.workflow_run_as_user_id, "name": ll.workflow_run_as_user_name}
                        if ll.workflow_run_as_user_id else "the person the lead is assigned to"),
        }
    return actions


# ── Setup choices ────────────────────────────────────────────────────────────

def list_close_options(
    kind: Annotated[Literal["teammates", "assignment_fields", "workflows", "smart_views"], Field(description=(
        "teammates: active Close users, who can be Group members. "
        "assignment_fields: lead Custom Fields that can hold an assigned person. "
        "workflows: active Workflows that Robin can trigger. "
        "smart_views: Smart Views of leads, which can become a lead filter unless they depend on the viewer."))],
    search: Search = None,
) -> dict:
    """
    List what Close offers for setting up Robin. Use it to find the ID of a
    teammate, an assignment field, a Workflow or a Smart View by name.
    """
    close = close_client()
    if kind == "teammates":
        options = [{"id": p["id"], "name": groups.display_name(p), "email": p["email"]}
                   for p in close.get_active_org_members()]
    elif kind == "assignment_fields":
        options = close.get_user_custom_fields()
    elif kind == "workflows":
        options = close.get_workflows()
    else:
        options = close.get_lead_smart_views()
    wanted = (search or "").strip().lower()
    found = [{**o, "name": o["name"] or o["id"]} for o in options]
    found = [o for o in found if wanted in o["name"].lower() or wanted in (o.get("email") or "").lower()]
    return {"kind": kind, **_capped("options", found)}


# ── Lead filters ─────────────────────────────────────────────────────────────

Filters = Annotated[Optional[Union[list[dict], dict]], Field(description="""\
Filters on leads, all of which must match, in the format of the `filters` \
argument of Close's own MCP server (list_objects). Pass on filters from there, \
or from a Smart View it returned, unchanged. Close's search API format also works.
Examples:
{"filter_type": "reference", "field": "status_id", "references": ["stat_..."]}
{"filter_type": "term", "field": "cf_...", "values": ["Inbound"]}
{"filter_type": "exists", "field": "cf_...", "is_set": false}
{"filter_type": "text", "field": "name", "text": "Acme"}
{"filter_type": "number_range", "field": "num_calls", "gte": 1}
{"filter_type": "date_range", "field": "created_at", "on_or_after": {"moment_type": "fixed", "value": "2026-01-31"}}
{"filter_type": "has_nested", "nested_object_type": "address", "filters": [...]}
{"filter_type": "has_related", "related_object_type": ["contact"], "related_filters": [...]}
{"filter_type": "not", "filter": {...}}; {"filter_type": "or", "filters": [...]}
CURRENT_USER isn't allowed: use the person's Close user ID.""")]
SmartViewId = Annotated[Optional[str], Field(
    description="A Smart View of leads to copy the filter from, in place of filters.")]


def preview_lead_filter(filters: Filters = None, smart_view_id: SmartViewId = None) -> dict:
    """
    Show which leads a filter or Smart View matches, before using it for a Lead
    List. Saves nothing. Returns the filter in plain words, how many leads match
    now, how many of those were created in the last 7 days, and the newest 10.
    A Lead List only acts on leads created after it starts, so the 7-day number
    suggests how many leads it would handle in a week. Show the person the plain
    words so they can check them.
    """
    close = close_client()
    query, notes = filter_preview.load_filter(close, filters, smart_view_id)
    return describe_filter(close, query, notes)


def describe_filter(close, query, notes) -> dict:
    """What a checked filter means and matches, for the person to look over."""
    found = filter_preview.preview(close, query)
    if found["matches_every_lead"]:
        notes.append("This matches every lead in the organization. Check that it's what the person wants.")
    if found["parts_that_exclude_nothing"]:
        notes.append("Some parts match every lead when used alone. Check their fields and values.")
    if found["parts_not_checked"]:
        notes.append("Robin didn't check whether every part has an effect. See parts_not_checked.")
    return {
        "filter_in_words": lead_filters.describe(query, filter_preview.names_for(close, query)),
        **found,
        "examples": [{"id": lead["id"], "name": lead.get("display_name"), "created_at": lead.get("date_created"),
                      "url": f"https://app.close.com/lead/{lead['id']}/"} for lead in found["examples"]],
        "notes": notes + ["Days in the filter start at midnight UTC, and times without a time zone are UTC."],
    }


# ── Activity ─────────────────────────────────────────────────────────────────

def search_activity(
    start_date: StartDate = None,
    end_date: EndDate = None,
    time_zone: TimeZone = "UTC",
    group_id: OnlyGroup = None,
    lead_list_id: OnlyLeadList = None,
    person_id: OnlyPerson = None,
    lead: Annotated[Optional[str], Field(
        description="Part of a lead's name, or its exact Close lead ID.")] = None,
    limit: Annotated[int, Field(ge=1, le=100, description="Most entries to return.")] = 25,
    cursor: Annotated[Optional[str], Field(
        description="next_cursor from the previous page. Keep the other arguments the same.")] = None,
) -> dict:
    """
    Find individual assignments and Workflow triggers in the Activity Log,
    newest first. Use it for "who got this lead?" or "what happened today?".
    For counts, use summarize_activity instead. "group" is the one the Lead List
    uses now, which may not be the one that received the lead. Entries of a Lead
    List deleted by an AI app are kept and marked. Deleting a Lead List or Group
    on Robin's website deletes its entries, so they aren't here.
    """
    start, end = _bounds(start_date, end_date, _zone(time_zone))
    query = _activity(start, end, group_id, lead_list_id, person_id, lead)
    if cursor:
        at, last_id = _read_cursor(cursor)
        query = query.filter(or_(
            AssignmentLog.assigned_at < at,
            and_(AssignmentLog.assigned_at == at, AssignmentLog.id < last_id)))
    rows = query.order_by(AssignmentLog.assigned_at.desc(), AssignmentLog.id.desc()).limit(limit + 1).all()
    more, rows = len(rows) > limit, rows[:limit]
    return {
        "entries": [_entry(row) for row in rows],
        "next_cursor": _make_cursor(rows[-1]) if more else None,
    }


def summarize_activity(
    group_by: Annotated[Literal["person", "group", "lead_list", "day"], Field(
        description="What to count by.")],
    start_date: StartDate = None,
    end_date: EndDate = None,
    time_zone: TimeZone = "UTC",
    group_id: OnlyGroup = None,
    lead_list_id: OnlyLeadList = None,
    person_id: OnlyPerson = None,
) -> dict:
    """
    Count assignments and Workflow triggers by person, Group, Lead List or day.
    Use it for "who got leads this week?" and "is it even?". Without dates it
    covers the last 7 days including today. Someone who received nothing isn't
    listed, so compare with get_group to spot them. Activity counts toward the
    Group its Lead List uses now, even if that was changed later; the row with no
    ID is for lists without one. Lead Lists deleted by an AI app still count, but
    those deleted on Robin's website, with or without their Group, don't.
    """
    zone = _zone(time_zone)
    today = datetime.now(zone).date()
    end_date = end_date or max(today, start_date or today)
    if start_date is None:
        start_date = end_date - min(timedelta(days=6), end_date - date.min)
    start, end = _bounds(start_date, end_date, zone)
    query = _activity(start, end, group_id, lead_list_id, person_id)

    if group_by == "day":
        rows = _count_by_day(query, start_date, end_date, zone)
    else:
        key, name = {
            "person": (AssignmentLog.close_user_id, AssignmentLog.close_user_name),
            "group": (Rotation.id, Rotation.name),
            "lead_list": (LeadList.id, LeadList.name),
        }[group_by]
        if group_by == "person":
            # Entries that only triggered a Workflow have no person.
            query_by = query.filter(key.isnot(None))
        else:
            query_by = query
        counted = query_by.with_entities(key, func.max(name), *_COUNTS).group_by(key).all()
        rows = sorted(
            ({"id": i, "name": n, "leads_assigned": a, "workflows_triggered": w} for i, n, a, w in counted),
            key=lambda r: (-r["leads_assigned"], -r["workflows_triggered"], r["name"] or ""))
    assigned, triggered = query.with_entities(*_COUNTS).one()
    return {
        "start_date": start_date.isoformat(), "end_date": end_date.isoformat(), "time_zone": time_zone,
        "total": {"leads_assigned": assigned, "workflows_triggered": triggered},
        "by_" + group_by: rows,
    }


# count() skips empty values, so these count rows where each thing happened.
_COUNTS = (func.count(AssignmentLog.close_user_id), func.count(AssignmentLog.workflow_id))


def _count_by_day(query, start_date, end_date, zone):
    assigned, triggered = Counter(), Counter()
    rows = query.with_entities(AssignmentLog.assigned_at, AssignmentLog.close_user_id, AssignmentLog.workflow_id)
    for at, person, workflow in rows.yield_per(1000):
        day = at.replace(tzinfo=timezone.utc).astimezone(zone).date()
        assigned[day] += person is not None
        triggered[day] += workflow is not None
    days = [start_date + timedelta(days=n) for n in range((end_date - start_date).days + 1)]
    return [{"day": d.isoformat(), "leads_assigned": assigned[d], "workflows_triggered": triggered[d]}
            for d in days]


def _activity(start, end, group_id, lead_list_id, person_id, search=None):
    if group_id:
        _group(group_id)
    if lead_list_id:
        _lead_list(lead_list_id, include_deleted=True)
    if person_id and not person_id.startswith("user_"):
        raise ToolRefused("person_id must be a Close user ID, which starts with user_, not a name.")
    return activity.activity_query(
        user().close_org_id, start=start, end=end,
        group_ids=[group_id] if group_id else None,
        lead_list_ids=[lead_list_id] if lead_list_id else None,
        user_ids=[person_id] if person_id else None,
        search=(search or "").strip() or None,
    )


def _entry(log):
    ll = log.lead_list
    return {
        "at": _utc(log.assigned_at),
        "lead": {"id": log.close_lead_id, "name": log.close_lead_name,
                 "url": f"https://app.close.com/lead/{log.close_lead_id}/"},
        "assigned_to": ({"close_user_id": log.close_user_id, "name": log.close_user_name}
                        if log.was_assigned else None),
        "workflow_triggered": ({"id": log.workflow_id, "name": log.workflow_name}
                               if log.was_workflow_triggered else None),
        "lead_list": {"id": ll.id, "name": ll.name, "deleted": ll.status == STATUS_DELETED},
        "group": {"id": ll.rotation.id, "name": ll.rotation.name} if ll.rotation else None,
    }


# ── Helpers ──────────────────────────────────────────────────────────────────

def _capped(name, items):
    """Results under ``name``, saying so if some were left out."""
    if len(items) <= MAX_LISTED:
        return {name: items}
    return {name: items[:MAX_LISTED],
            "note": f"Showing {MAX_LISTED} of {len(items)}. Use search to narrow them down."}


def _named(items, search):
    wanted = (search or "").strip().lower()
    return [i for i in items if wanted in i.name.lower()]


def _utc(value):
    """A stored (naive UTC) time as text, or None."""
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


def _zone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ToolRefused("That time zone isn't known. Use an IANA name such as America/New_York.") from None


def _bounds(start_date, end_date, zone):
    """Turn whole days in ``zone`` into naive UTC times: start inclusive, end exclusive."""
    if start_date and end_date:
        if end_date < start_date:
            raise ToolRefused("The end date is before the start date.")
        if (end_date - start_date).days >= MAX_RANGE_DAYS:
            raise ToolRefused(f"Choose a range of {MAX_RANGE_DAYS} days or less.")
    try:
        return (_midnight(start_date, zone) if start_date else None,
                _midnight(end_date + timedelta(days=1), zone) if end_date else None)
    except OverflowError:
        raise ToolRefused("That date is out of range.") from None


def _midnight(day, zone):
    return datetime.combine(day, time(), zone).astimezone(timezone.utc).replace(tzinfo=None)


def _make_cursor(row):
    return base64.urlsafe_b64encode(f"{row.assigned_at.isoformat()}|{row.id}".encode()).decode()


def _read_cursor(cursor):
    try:
        at, _, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        return datetime.fromisoformat(at), row_id
    except (binascii.Error, ValueError):
        raise ToolRefused("That cursor isn't valid. Start again without one.") from None
