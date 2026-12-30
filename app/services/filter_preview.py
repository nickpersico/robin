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
MAX_SMART_VIEWS = 5
EVERY_LEAD = {"type": "and", "queries": [{"type": "object_type", "object_type": "lead"}]}


def load_filter(close, filters=None, smart_view_id=None):
    """
    Return ``(checked query, notes for the person)`` from filters or from a
    Smart View. Raises ``ValidationError`` if either can't be used as it is.
    """
    if (filters is None) == (not smart_view_id):
        raise ValidationError("Send either filters or a Smart View, not both.")
    copied, limited = [], [False]

    def load(view_id, inside=()):
        """A Smart View's query, with any Smart Views it uses copied into it."""
        if view_id in inside:
            raise ValidationError("That Smart View refers back to itself.")
        copied.append(view_id)
        if len(copied) > MAX_SMART_VIEWS:
            raise ValidationError(f"The filter uses more than {MAX_SMART_VIEWS} Smart Views.")
        search = _smart_view_search(close, view_id)
        return copy(lead_filters.from_query(search), search, (*inside, view_id))

    def copy(query, source, inside=()):
        limited[0] = limited[0] or (isinstance(source, dict) and bool(source.get("results_limit")))
        return lead_filters.copy_smart_views(query, lambda view_id: load(view_id, inside))

    query = load(smart_view_id) if smart_view_id else copy(lead_filters.from_filters(filters), filters)
    notes = []
    if copied:
        notes.append("This uses a copy of the Smart View's filter. Later changes to the Smart View won't change it.")
    if limited[0]:
        notes.append("The search has a limit on results, which Robin doesn't use.")
    return query, notes


def preview(close, query) -> dict:
    """Ask Close what a checked query matches."""
    parts = lead_filters.conditions(query)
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
    idle, unchecked = _idle_parts(close, parts, everyone)
    return {
        "matches_now": total,
        "created_in_last_7_days": recent,
        "all_leads": everyone,
        "matches_every_lead": matches_every_lead(query, total, everyone),
        "parts_that_exclude_nothing": idle,
        "parts_not_checked": unchecked,
        "examples": leads,
    }


def matches_every_lead(query, total, everyone) -> bool:
    return not lead_filters.conditions(query) or (everyone > 0 and total >= everyone)


def _idle_parts(close, parts, everyone):
    """
    Return ``(parts that match every lead when used alone, parts not checked)``
    in plain words. The first is either harmless or a sign that Close didn't
    understand them. Best effort: the preview is still useful without it.
    """
    alone = [{"type": "and", "queries": [*EVERY_LEAD["queries"], part]} for part in parts]
    if len(parts) < 2 or not everyone:
        return [], []
    idle, checked = [], 0
    try:
        for query in alone[:MAX_PARTS_CHECKED]:
            if close.find_leads(query)[0] >= everyone:
                idle.append(query)
            checked += 1
    except CloseAPIError as e:
        logger.info("Stopped checking filter parts: %s", e)
    return [lead_filters.describe(q) for q in idle], [lead_filters.describe(q) for q in alone[checked:]]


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


def _smart_view_search(close, smart_view_id) -> dict:
    """What a Smart View searches for, in Close's search API format."""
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
    if view.get("type") != "lead":
        raise ValidationError(f"The Smart View \"{view.get('name')}\" doesn't list leads. Choose one that does.")
    if not view.get("s_query"):
        raise ValidationError(f"The Smart View \"{view.get('name')}\" uses Close's older search format. "
                              "Open it in Close, save it again, then retry.")
    return view["s_query"]
