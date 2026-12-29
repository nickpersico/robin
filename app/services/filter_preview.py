"""
Loading a lead filter for a Lead List, and showing what it matches in Close.
"""
import logging
import re
from datetime import datetime, timedelta

from . import lead_filters
from .assignment_engine import _inject_date_filter
from .close_api import CloseAPIError
from .errors import ValidationError
from .groups import display_name

logger = logging.getLogger(__name__)

EXAMPLES = 10
RECENT = timedelta(days=7)
# Each part checked on its own is another request to Close.
MAX_PARTS_CHECKED = 5
EVERY_LEAD = {"type": "and", "queries": [{"type": "object_type", "object_type": "lead"}]}


def load_filter(close, filters=None, smart_view_id=None):
    """
    Return ``(checked query, notes for the person)`` from filters or from a
    Smart View. Raises ``ValidationError`` if either can't be used as it is.
    """
    if (filters is None) == (not smart_view_id):
        raise ValidationError("Send either filters or a Smart View, not both.")
    notes = []
    if smart_view_id:
        view = _smart_view(close, smart_view_id)
        if view.get("type") != "lead":
            raise ValidationError("That Smart View doesn't list leads. Choose one that does.")
        search = view.get("s_query")
        if not search:
            raise ValidationError(
                "That Smart View uses Close's older search format. Open it in Close, save it again, then retry.")
        query = lead_filters.from_query(search)
        notes.append("This is a copy of the Smart View. Later changes to the Smart View won't change it.")
        if search.get("results_limit"):
            notes.append("The Smart View has a limit on results, which Robin doesn't use.")
    else:
        query = lead_filters.from_filters(filters)

    referenced = lead_filters.smart_view_ids(query)
    if len(referenced) > 10:
        raise ValidationError("The filter refers to more than 10 Smart Views.")
    for other_id in referenced:
        _smart_view(close, other_id)
    if referenced:
        notes.append("The filter refers to a Smart View, so later changes to that Smart View will change it.")
    return query, notes


def preview(close, query) -> dict:
    """Ask Close what a checked query matches."""
    try:
        total, leads = close.find_leads(query, EXAMPLES)
    except CloseAPIError as e:
        if e.status_code != 400:
            raise
        logger.info("Close refused a filter: %s", e)
        # The reply is about the caller's own filter, so it helps them fix it.
        reason = re.sub(r"\s+", " ", str(e).split(" — ", 1)[-1])[:300]
        raise ValidationError(f"Close didn't accept this filter. Check its field names and values. "
                              f"Close said: {reason}") from e
    everyone, _ = close.find_leads(EVERY_LEAD)
    recent, _ = close.find_leads(_inject_date_filter(query, datetime.utcnow() - RECENT))
    return {
        "matches_now": total,
        "created_in_last_7_days": recent,
        "all_leads": everyone,
        "matches_every_lead": matches_every_lead(query, total, everyone),
        "parts_that_exclude_nothing": _idle_parts(close, query, everyone),
        "examples": leads,
    }


def matches_every_lead(query, total, everyone) -> bool:
    return not lead_filters.conditions(query) or (everyone > 0 and total >= everyone)


def _idle_parts(close, query, everyone):
    """
    Describe parts that match every lead when used alone. That is either
    harmless or a sign that Close didn't understand them.
    """
    parts = lead_filters.conditions(query)
    if len(parts) < 2 or not everyone:
        return []
    idle = []
    for part in parts[:MAX_PARTS_CHECKED]:
        alone = {"type": "and", "queries": [*EVERY_LEAD["queries"], part]}
        if close.find_leads(alone)[0] >= everyone:
            idle.append(alone)
    return [lead_filters.describe(q) for q in idle]


def names_for(close, query) -> dict:
    """Look up names for the IDs in a query. Leaves out any it can't find."""
    ids, names = lead_filters.referenced_ids(query), {}
    sources = []
    if any("cf_" in i for i in ids):
        sources += [f"/custom_field/{kind}/" for kind in ("lead", "contact", "opportunity")]
    if any(i.startswith("stat_") for i in ids):
        sources += ["/status/lead/", "/status/opportunity/"]
    try:
        for path in sources:
            if ids - set(names):
                names.update((i, n) for i, n in close.get_names(path).items() if i in ids)
        if any(i.startswith("user_") for i in ids):
            names.update((p["id"], display_name(p)) for p in close.get_active_org_members() if p["id"] in ids)
    except CloseAPIError as e:
        logger.warning("Could not look up names for a filter: %s", e)
    return names


def _smart_view(close, smart_view_id):
    if not re.fullmatch(r"save_[A-Za-z0-9]+", smart_view_id):
        raise ValidationError("That isn't a Smart View ID. Use list_close_options to find it.")
    try:
        view = close.get_smart_view(smart_view_id)
    except CloseAPIError as e:
        if e.status_code == 404:
            raise ValidationError("There is no Smart View with that ID that this person can see.") from e
        raise
    if view.get("is_user_dependent"):
        raise ValidationError(
            f"The Smart View \"{view.get('name')}\" depends on who is looking, such as \"my leads\". "
            "Robin checks leads with a teammate's connection, so choose one that names people instead.")
    return view
