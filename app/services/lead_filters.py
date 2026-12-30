"""
Lead filters from outside the website: AI apps and Smart Views.

Close describes filters in two ways. Its MCP server, and so the AI apps that
work with it, uses ``{"filter_type": ..., "field": "created_at"}``. Its search
API, which Robin's lead checks use, wants ``{"type": "field_condition", ...}``.
This module turns the first into the second, checks both, and describes the
result in plain words.

Close can ignore parts of a search it doesn't understand, which would quietly
widen a Lead List. So nothing here is passed along on trust: a part that isn't
recognised is refused, and the message says which part.
"""
import re
from datetime import date, datetime, timezone

from .errors import ValidationError

MAX_CONDITIONS = 500
MAX_DEPTH = 12

# Close's MCP name -> search API name, where they differ.
_OBJECT_TYPES = {
    "email": "activity.email", "call": "activity.call", "note": "activity.note",
    "meeting": "activity.meeting", "sms": "activity.sms", "whatsapp": "activity.whatsapp_message",
    "custom_activity": "activity.custom_activity", "lead_status_change": "activity.lead_status_change",
    "opportunity_status_change": "activity.opportunity_status_change", "task": "task.lead",
}
_FIELDS = {"created_at": "date_created", "updated_at": "date_updated"}
_FIELDS_BY_TYPE = {("opportunity", "close_at"): "date_won", ("contact", "timezone_id"): "timezone"}
# MCP fields with no search API name that Robin knows of, and what to use instead.
_UNSUPPORTED_FIELDS = {
    ("lead", "timezone_id"): "Use a contact's timezone_id.",
    ("contact_phone", "timezone_id"): "Use a contact's timezone_id.",
    **{("contact", name): "Use has_nested with contact_email and its email field."
       for name in ("email", "primary_email")},
    **{("contact", name): "Use has_nested with contact_phone and its phone field."
       for name in ("phone", "primary_phone")},
}

# What a lead can be related to directly, and what is reached through its contacts.
_ON_LEAD = re.compile(r"(activity|task)\.[a-z_]+|contact|opportunity|address|custom_object")
_ON_CONTACT = {"contact_email", "contact_phone", "contact_url", "sequence_subscription"}

_ID_TYPES = {
    "user": "user", "group": "group", "lead": "lead", "cont": "contact", "oppo": "opportunity",
    "pipe": "pipeline", "seq": "sequence", "save": "saved_search",
}

_TEXT_MODES = {"full_words", "phrase", "beginning_of_words", "exact_value"}
_RANGES = {f"{when}-{unit}" for when in ("last", "this", "next") for unit in ("week", "month", "quarter", "year")} | {
    "yesterday", "today", "tomorrow", "all-time"} | {
    f"closest-{day}" for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}
_UNITS = ("years", "months", "weeks", "days", "hours", "minutes", "seconds")
_PERIODS = {"second", "minute", "hour", "day", "week", "month", "quarter", "year"}

_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]*")
_CUSTOM_FIELD = re.compile(r"(?:custom\.)?([a-z]*cf_[A-Za-z0-9]+)")
_ID = re.compile(r"[A-Za-z0-9_\-]{1,100}")

_ME = ('depends on who is looking ("me" or "my"). Robin checks leads with a teammate\'s connection, '
       "so name the person by their Close user ID instead.")


class FilterError(ValidationError):
    """Part of a filter can't be used. The message names the part."""

    def __init__(self, where, problem):
        super().__init__(f"{where}: {problem}")


# ── Entry points ─────────────────────────────────────────────────────────────

def from_filters(filters) -> dict:
    """
    Turn an AI app's filters into a checked search API query. Takes a list in
    the Close MCP format, or one query already in the search API format.
    """
    if isinstance(filters, dict):
        if "filter_type" not in filters:
            return from_query(filters)
        filters = [filters]
    if not isinstance(filters, list):
        raise FilterError("filters", "must be a list of filters.")
    if len(filters) == 1 and isinstance(filters[0], dict) and "filter_type" not in filters[0]:
        return from_query(filters[0])
    parts = [_translate(f, "lead", f"filters[{i}]", 1) for i, f in enumerate(filters)]
    return from_query({"type": "and", "queries": parts})


def from_query(query) -> dict:
    """Check a search API query (or a whole exported search) and limit it to leads."""
    if isinstance(query, dict) and "query" in query and "type" not in query:
        query = query["query"]
    parts = _flat(query)
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "object_type" and not part.get("negate") \
                and part.get("object_type") != "lead":
            raise FilterError("filter", f"finds {part.get('object_type')} records. "
                                        "Robin needs a filter that finds leads.")
    count = [0]
    for i, part in enumerate(parts):
        _check(part, f"filter[{i}]", "lead", 1, count)
    parts = [p for p in parts if p["type"] != "object_type" or p.get("negate")]
    return {"type": "and", "queries": [{"type": "object_type", "object_type": "lead"}, *parts]}


def _flat(query, depth=1):
    """The parts of nested "and" groups as one list, so each can be checked alone."""
    if not isinstance(query, dict) or query.get("type") != "and" or query.get("negate"):
        return [query]
    _keys(query, set(), {"queries", "negate"}, "filter")
    if not isinstance(query.get("queries", []), list) or depth > MAX_DEPTH:
        raise FilterError("filter", "has a group that isn't a list, or is nested too deeply.")
    return [part for q in query.get("queries", []) for part in _flat(q, depth + 1)]


def conditions(query) -> list:
    """The top-level parts of a query from this module, without the lead marker."""
    return query["queries"][1:]


def copy_smart_views(query, load) -> dict:
    """
    Replace each reference to a Smart View with the query ``load(id)`` returns.
    Lead checks run as another teammate, who may not be able to see it.
    """
    def copy(q, on_lead):
        if q["type"] in ("saved_search", "any_of_saved_search"):
            if not on_lead:
                raise FilterError("filter", "uses a Smart View of related records. "
                                            "Send that Smart View's own filters instead.")
            ids = q.get("saved_search_ids") or [q["saved_search_id"]]
            found = _any([load(i) for i in ids])
            return _negate(found) if q.get("negate") else found
        q = dict(q)
        if "queries" in q:
            q["queries"] = [copy(part, on_lead) for part in q["queries"]]
        if q.get("related_query"):
            q["related_query"] = copy(q["related_query"], False)
        return q
    return from_query(copy(query, True))


def referenced_ids(query) -> set:
    """IDs of custom fields, people and statuses in the query, for looking up names."""
    found = set()
    for node in _walk(query):
        found.update(node.get("status_ids", []))
        if node["type"] == "field_condition":
            found.add(node["field"].get("custom_field_id"))
            found.update(node["condition"].get("object_ids", []))
    return found - {None}


# ── From the MCP format ──────────────────────────────────────────────────────

def _translate(f, this, where, depth):
    if not isinstance(f, dict):
        raise FilterError(where, "must be an object with a filter_type.")
    if depth > MAX_DEPTH:
        raise FilterError(where, "is nested too deeply.")
    kind = f.get("filter_type")
    allowed = _ARGUMENTS.get(kind) if isinstance(kind, str) else None
    if allowed is None:
        reason = _REFUSED.get(str(kind), "isn't a filter type Robin knows.")
        raise FilterError(where, f"{kind!r} {reason}")
    where = f"{where} ({kind}{' on ' + str(f['field']) if f.get('field') else ''})"
    unknown = set(f) - allowed - {"filter_type"}
    if unknown:
        raise FilterError(where, f"has parts Robin doesn't know: {', '.join(sorted(map(str, unknown)))}.")

    if kind in ("and", "or"):
        parts = _list(f, "filters", where)
        return {"type": kind, "queries": [
            _translate(p, this, f"{where}.filters[{i}]", depth + 1) for i, p in enumerate(parts)]}
    if kind == "not":
        return _negate(_translate(f.get("filter"), this, f"{where}.filter", depth + 1))
    if kind == "has_related":
        types = _list(f, "related_object_type", where)
        return _any([_related(this, _OBJECT_TYPES.get(str(t), t), f.get("related_filters"), where, depth) for t in types])
    if kind == "has_nested":
        return _related(this, f.get("nested_object_type"), f.get("filters"), where, depth)
    if kind == "saved_search":
        return {"type": "any_of_saved_search", "saved_search_ids": _list(f, "saved_search_ids", where)}
    if kind == "id":
        return _any([{"type": "id", "value": i} for i in _list(f, "ids", where)])
    if kind == "in_status":
        if this not in ("lead", "opportunity"):
            raise FilterError(where, "only works on leads and opportunities.")
        return {"type": "in_status", "status_ids": _list(f, "status_ids", where), **_bounds(f, where)}
    if kind == "text" and f.get("field") is None:
        texts = f.get("text") if isinstance(f.get("text"), list) else [f.get("text")]
        return _any([{"type": "text", "mode": f.get("mode", "full_words"), "value": t} for t in texts])

    condition, negate = _condition(kind, f, this, where)
    query = {"type": "field_condition", "field": _field(f.get("field"), this, where), "condition": condition}
    return _negate(query) if negate else query


# Every property each filter type may have.
_ARGUMENTS = {
    "and": {"filters"}, "or": {"filters"}, "not": {"filter"},
    "has_related": {"related_object_type", "related_filters"},
    "has_nested": {"nested_object_type", "filters"},
    "saved_search": {"saved_search_ids"}, "id": {"ids"},
    "in_status": {"status_ids", "on_or_after", "before"},
    "text": {"field", "text", "mode"}, "exists": {"field", "is_set"},
    "reference": {"field", "references", "reference_type"}, "boolean": {"field", "value"},
    "date_range": {"field", "on_or_after", "before"}, "predefined_date_range": {"field", "range"},
    "term": {"field", "values"}, "number": {"field", "value"},
    "number_range": {"field", "gt", "gte", "lt", "lte"}, "timezone": {"field", "values"},
}
_CHANGES_BY_HOUR = ("depends on the time of day. Robin acts on a lead once, soon after it's created, "
                    "so it would miss leads created at other times.")
_REFUSED = {
    "local_time": _CHANGES_BY_HOUR,
    "in_communication_window": _CHANGES_BY_HOUR,
    "slice": "has no equivalent in the search that Robin uses.",
}


def _condition(kind, f, this, where):
    """``(condition, whether to negate it)`` for a filter on one field."""
    if kind == "text":
        mode, text = f.get("mode", "full_words"), f.get("text")
        if isinstance(text, list):
            return {"type": "multiple_text", "mode": mode, "values": text}, False
        return {"type": "text", "mode": mode, "value": text}, False
    if kind == "exists":
        if not isinstance(f.get("is_set"), bool):
            raise FilterError(where, "is_set must be true or false.")
        return {"type": "exists"}, not f["is_set"]
    if kind == "reference":
        ids = _list(f, "references", where)
        if "CURRENT_USER" in ids:
            raise FilterError(where, _ME)
        return {"type": "reference", "object_ids": ids,
                "reference_type": f.get("reference_type") or _reference_type(ids, this, where)}, False
    if kind == "number":
        value = f.get("value")
        if isinstance(value, list):
            return {"type": "multiple_numbers", "values": value}, False
        return {"type": "number", "value": value}, False
    if kind == "number_range":
        return {"type": "number_range", **{k: f[k] for k in ("gt", "gte", "lt", "lte") if f.get(k) is not None}}, False
    if kind == "date_range":
        return {"type": "moment_range", **_bounds(f, where)}, False
    if kind == "predefined_date_range":
        return {"type": "predefined_relative_date_range", "value": _hyphens(f.get("range"))}, False
    if kind == "timezone":
        return {"type": "timezone_name", "values": _list(f, "values", where)}, False
    if kind == "term":
        return {"type": "term", "values": _list(f, "values", where)}, False
    return {"type": "boolean", "value": f.get("value")}, False


def _field(name, this, where):
    if not isinstance(name, str):
        raise FilterError(where, "needs a field.")
    custom = _CUSTOM_FIELD.fullmatch(name)
    if custom:
        return {"type": "custom_field", "custom_field_id": custom.group(1)}
    if (this, name) in _UNSUPPORTED_FIELDS:
        raise FilterError(where, f"Robin can't filter on this field here. {_UNSUPPORTED_FIELDS[this, name]}")
    name = _FIELDS_BY_TYPE.get((this, name)) or _FIELDS.get(name, name)
    return {"type": "regular_field", "object_type": this, "field_name": name}


def _reference_type(ids, this, where):
    """The kind of thing the IDs are, from their prefix."""
    kinds = set()
    for i in ids:
        prefix = str(i).split("_")[0]
        if prefix == "stat" and this in ("lead", "opportunity"):
            kinds.add(f"status.{this}")
        else:
            kinds.add(_ID_TYPES.get(prefix))
    if len(kinds) != 1 or None in kinds:
        raise FilterError(where, "set reference_type, because Robin can't tell what these IDs are.")
    return kinds.pop()


def _related(this, related, filters, where, depth):
    if not isinstance(filters, list) or not isinstance(related, str):
        raise FilterError(where, "needs a type of related record and a list of filters for it.")
    if this == "lead" and related in _ON_CONTACT:
        inner = _related("contact", related, filters, where, depth)
        return {"type": "has_related", "this_object_type": "lead", "related_object_type": "contact",
                "related_query": inner}
    direct = (this == "lead" and _ON_LEAD.fullmatch(related)) or (
        this == "contact" and related in _ON_CONTACT)
    if not direct:
        raise FilterError(where, f"Robin can't look up {related!r} records from a {this}. "
                                 "Filter on the lead's own related records instead.")
    query = {"type": "has_related", "this_object_type": this, "related_object_type": related}
    parts = [_translate(p, related, f"{where}.{related}[{i}]", depth + 1) for i, p in enumerate(filters)]
    if parts:
        query["related_query"] = parts[0] if len(parts) == 1 else {"type": "and", "queries": parts}
    return query


def _bounds(f, where):
    return {side: _moment(f[side], f"{where}.{side}") for side in ("on_or_after", "before") if f.get(side) is not None}


def _moment(m, where):
    kind = m.get("moment_type") if isinstance(m, dict) else None
    allowed = _MOMENT_ARGUMENTS.get(kind) if isinstance(kind, str) else None
    if allowed is None:
        raise FilterError(where, f"{kind!r} isn't a kind of date Robin knows.")
    unknown = set(m) - allowed - {"moment_type"}
    if unknown:
        raise FilterError(where, f"{kind} doesn't take {', '.join(sorted(map(str, unknown)))}.")
    if kind == "now":
        return {"type": "now"}
    if kind == "fixed":
        return _fixed(m.get("value"), where)
    if kind in ("start_of", "end_of"):
        return _edge(m.get("range"), kind.split("_")[0])
    if kind == "offset_from_now":
        offset = _offset(m, where)
        moment = {"type": "offset", "direction": m.get("direction"), "offset": offset, "moment": {"type": "now"}}
        if any(offset[u] for u in ("years", "months", "weeks", "days")):
            moment["which_day_end"] = m.get("which_day_end", "start")
        return moment
    return {"type": "offset", "direction": m.get("direction"), "offset": _offset(m, where),
            "moment": _edge(m.get("range"), m.get("which"))}


_MOMENT_ARGUMENTS = {
    "now": set(), "fixed": {"value"}, "start_of": {"range"}, "end_of": {"range"},
    "offset_from_now": {"direction", "offset", "which_day_end"},
    "offset_from_range": {"direction", "offset", "range", "which"},
}


def _offset(m, where):
    given = m.get("offset")
    if not isinstance(given, dict) or set(given) - set(_UNITS):
        raise FilterError(where, f"offset must use only {', '.join(_UNITS)}.")
    return {unit: given.get(unit, 0) for unit in _UNITS}


def _edge(name, which):
    return {"type": "start_end_of_predefined_relative_period", "range": _hyphens(name), "which": which}


def _hyphens(name):
    return name.replace("_", "-") if isinstance(name, str) else name


def _fixed(value, where):
    try:
        if len(value) == 10:
            # Both ends use the start of the day: "before" doesn't include its day.
            return {"type": "fixed_local_date", "value": date.fromisoformat(value).isoformat(), "which": "start"}
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise FilterError(where, "isn't a date Robin can read. Use YYYY-MM-DD.") from None
    if at.tzinfo is None:
        return {"type": "fixed_local", "value": at.isoformat()}
    return {"type": "fixed_utc", "value": at.astimezone(timezone.utc).isoformat()}


def _any(queries):
    return queries[0] if len(queries) == 1 else {"type": "or", "queries": queries}


def _negate(query):
    return {**query, "negate": not query.get("negate", False)}


def _list(f, key, where):
    if not isinstance(f.get(key), list) or not f[key]:
        raise FilterError(where, f"{key} must be a list with at least one entry.")
    return f[key]


# ── Checking a search API query ──────────────────────────────────────────────

def _check(q, where, this, depth, count):
    """Raise unless every part of ``q``, a filter on ``this`` type, is one Robin knows Close understands."""
    if not isinstance(q, dict):
        raise FilterError(where, "must be an object with a type.")
    count[0] += 1
    if depth > MAX_DEPTH or count[0] > MAX_CONDITIONS:
        raise FilterError(where, "the filter is too large.")
    kind = q.get("type")
    if not isinstance(kind, str) or kind not in _QUERY_KEYS:
        raise FilterError(where, f"{kind!r} isn't a filter type Robin knows.")
    required, optional = _QUERY_KEYS[kind]
    _keys(q, required, optional | {"negate"}, where)
    if not isinstance(q.get("negate", False), bool):
        raise FilterError(where, "negate must be true or false.")

    if kind in ("and", "or"):
        if not isinstance(q["queries"], list) or not q["queries"]:
            raise FilterError(where, f"an empty {kind!r} group has no meaning.")
        for i, part in enumerate(q["queries"]):
            _check(part, f"{where}.queries[{i}]", this, depth + 1, count)
    elif kind == "has_related":
        _names(where, q["this_object_type"], q["related_object_type"])
        _same_type(q["this_object_type"], this, where)
        related = q.get("related_query")
        # Close treats an empty group here as "any related record".
        if related is not None and related != {"type": "and", "queries": []}:
            _check(related, f"{where}.{q['related_object_type']}", q["related_object_type"], depth + 1, count)
    elif kind == "field_condition":
        _check_field(q["field"], this, where)
        _check_condition(q["condition"], where)
    elif kind == "text":
        _check_text(q["mode"], [q["value"]], where)
    elif kind == "object_type":
        _names(where, q["object_type"])
    elif kind == "id":
        _ids([q["value"]], where)
    elif kind == "saved_search":
        _ids([q["saved_search_id"]], where)
    elif kind == "any_of_saved_search":
        _ids(q["saved_search_ids"], where)
        if len(q["saved_search_ids"]) > 10:
            raise FilterError(where, "can name at most 10 Smart Views.")
    elif kind == "in_status":
        _ids(q["status_ids"], where)
        _check_bounds(q, where)


# type -> (required, optional) properties.
_QUERY_KEYS = {
    "and": ({"queries"}, set()), "or": ({"queries"}, set()), "match_all": (set(), set()),
    "object_type": ({"object_type"}, set()), "field_condition": ({"field", "condition"}, set()),
    "has_related": ({"this_object_type", "related_object_type"}, {"related_query"}),
    "text": ({"mode", "value"}, set()), "id": ({"value"}, set()),
    "saved_search": ({"saved_search_id"}, set()), "any_of_saved_search": ({"saved_search_ids"}, set()),
    "in_status": ({"status_ids"}, {"on_or_after", "before"}),
}
_NUMBER_BOUNDS = {"gt", "gte", "lt", "lte"}
_CONDITION_KEYS = {
    "text": ({"mode", "value"}, set()), "multiple_text": ({"mode", "values"}, set()),
    "term": ({"values"}, set()), "reference": ({"reference_type", "object_ids"}, set()),
    "exists": (set(), set()), "boolean": ({"value"}, set()),
    "number": ({"value"}, set()), "multiple_numbers": ({"values"}, set()),
    "number_range": (set(), _NUMBER_BOUNDS), "moment_range": (set(), {"on_or_after", "before"}),
    "exact_moment": ({"at"}, set()), "fixed_date_range": (set(), _NUMBER_BOUNDS),
    "predefined_relative_date_range": ({"value"}, set()), "timezone_name": ({"values"}, set()),
}
_MOMENT_KEYS = {
    "now": (set(), set()), "fixed_utc": ({"value"}, set()), "fixed_local": ({"value"}, set()),
    "fixed_local_date": ({"value", "which"}, set()),
    "offset": ({"direction", "offset"}, {"moment", "which_day_end"}),
    "start_end_of_period": ({"period", "which"}, {"moment"}),
    "start_end_of_predefined_relative_period": ({"range", "which"}, set()),
}


def _same_type(given, this, where):
    if given != this:
        raise FilterError(where, f"is about a {given}, but this part of the filter is about a {this}.")


def _check_field(field, this, where):
    kind = field.get("type") if isinstance(field, dict) else None
    if kind == "custom_field":
        _keys(field, {"custom_field_id"}, set(), where)
        _ids([field["custom_field_id"]], where)
    elif kind == "regular_field":
        _keys(field, {"object_type", "field_name"}, set(), where)
        _names(where, field["object_type"], field["field_name"])
        _same_type(field["object_type"], this, where)
    else:
        raise FilterError(where, f"{kind!r} isn't a kind of field Robin knows.")


def _check_condition(c, where):
    kind = c.get("type") if isinstance(c, dict) else None
    if kind == "current_user":
        raise FilterError(where, _ME)
    if kind == "local_time":
        raise FilterError(where, _CHANGES_BY_HOUR)
    if not isinstance(kind, str) or kind not in _CONDITION_KEYS:
        raise FilterError(where, f"{kind!r} isn't a condition Robin knows.")
    _keys(c, *_CONDITION_KEYS[kind], where)
    if kind == "text":
        _check_text(c["mode"], [c["value"]], where)
    elif kind == "multiple_text":
        _check_text(c["mode"], c["values"], where)
    elif kind in ("term", "timezone_name"):
        _strings(c["values"], where)
        if kind == "timezone_name" and not all("/" in v or v == "UTC" for v in c["values"]):
            raise FilterError(where, "use full time zone names, such as America/New_York.")
    elif kind == "reference":
        _names(where, c["reference_type"])
        _ids(c["object_ids"], where)
        if "CURRENT_USER" in c["object_ids"]:
            raise FilterError(where, _ME)
    elif kind == "boolean" and not isinstance(c["value"], bool):
        raise FilterError(where, "value must be true or false.")
    elif kind in ("number", "multiple_numbers", "number_range"):
        numbers = {"number": lambda: [c["value"]], "multiple_numbers": lambda: c["values"],
                   "number_range": lambda: [c[k] for k in _NUMBER_BOUNDS if c.get(k) is not None]}[kind]()
        if not isinstance(numbers, list) or not numbers or not all(
                isinstance(n, (int, float)) and not isinstance(n, bool) for n in numbers):
            raise FilterError(where, "needs at least one number.")
    elif kind == "predefined_relative_date_range":
        _one_of(c["value"], _RANGES, where)
    elif kind == "fixed_date_range":
        _strings([c[k] for k in _NUMBER_BOUNDS if c.get(k) is not None], where)
    elif kind == "exact_moment":
        _check_moment(c["at"], where, 0)
    elif kind == "moment_range":
        if c.get("on_or_after") is None and c.get("before") is None:
            raise FilterError(where, "needs on_or_after or before.")
        _check_bounds(c, where)


def _check_bounds(q, where):
    for side in ("on_or_after", "before"):
        if q.get(side) is not None:
            _check_moment(q[side], f"{where}.{side}", 0)


def _check_moment(m, where, depth):
    kind = m.get("type") if isinstance(m, dict) else None
    if not isinstance(kind, str) or kind not in _MOMENT_KEYS or depth > 3:
        raise FilterError(where, f"{kind!r} isn't a kind of date Robin knows.")
    _keys(m, *_MOMENT_KEYS[kind], where)
    if kind.startswith("fixed"):
        _strings([m["value"]], where)
    if "which" in m:
        _one_of(m["which"], {"start", "end"}, where)
    if "range" in m:
        _one_of(m["range"], _RANGES, where)
    if "period" in m:
        _one_of(m["period"], _PERIODS, where)
    if kind == "offset":
        _one_of(m["direction"], {"past", "future"}, where)
        _one_of(m.get("which_day_end") or "start", {"start", "end"}, where)
        offset = m["offset"]
        if not isinstance(offset, dict) or set(offset) - set(_UNITS) or not all(
                isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in offset.values()):
            raise FilterError(where, f"offset must be whole numbers of {', '.join(_UNITS)}.")
    if m.get("moment") is not None:
        _check_moment(m["moment"], where, depth + 1)


def _keys(thing, required, optional, where):
    missing = required - set(thing)
    unknown = set(thing) - required - optional - {"type"}
    if missing:
        raise FilterError(where, f"is missing {', '.join(sorted(missing))}.")
    if unknown:
        raise FilterError(where, f"has parts Robin doesn't know: {', '.join(sorted(map(str, unknown)))}.")


def _names(where, *names):
    for name in names:
        if not isinstance(name, str) or not all(_FIELD_NAME.fullmatch(part) for part in name.split(".")):
            raise FilterError(where, f"{name!r} isn't a name Close uses.")


def _ids(values, where):
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and _ID.fullmatch(v) for v in values):
        raise FilterError(where, "needs at least one valid Close ID.")


def _strings(values, where):
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and v.strip() for v in values):
        raise FilterError(where, "needs text that isn't empty.")


def _check_text(mode, values, where):
    _one_of(mode, _TEXT_MODES, where)
    _strings(values, where)


def _one_of(value, allowed, where):
    if not isinstance(value, str) or value not in allowed:
        raise FilterError(where, f"{value!r} isn't one of: {', '.join(sorted(allowed))}.")


def _walk(q):
    yield q
    for part in q.get("queries", []):
        yield from _walk(part)
    if q.get("related_query"):
        yield from _walk(q["related_query"])


# ── Plain words ──────────────────────────────────────────────────────────────

def describe(query, names=None) -> str:
    """Say what a checked query matches. ``names`` maps Close IDs to names."""
    return " AND ".join(_say(q, names or {}) for q in conditions(query)) or "every lead"


_CENTS = {"value", "expected_value", "annualized_value", "annualized_expected_value"}


def _say(q, names):
    kind = q["type"]
    if kind in ("and", "or"):
        words = "(" + f" {kind.upper()} ".join(_say(p, names) for p in q["queries"]) + ")"
    elif kind == "field_condition":
        words = f"{_say_field(q['field'], names)} {_say_condition(q['condition'], names)}"
        if q["field"].get("field_name") in _CENTS and q["field"]["object_type"] == "opportunity":
            words += " (in cents)"
    elif kind == "has_related":
        words = f"has a related {_plain(q['related_object_type'])}"
        if q.get("related_query") and q["related_query"] != {"type": "and", "queries": []}:
            inner = _say(q["related_query"], names)
            words += f" where {inner}" if inner.startswith("(") and q["related_query"].get("queries") \
                else f" where ({inner})"
    elif kind == "text":
        words = f"any text {_say_text(q['mode'], [q['value']])}"
    elif kind == "in_status":
        words = f"was in status {_say_ids(q['status_ids'], names)}{_say_bounds(q)}"
    elif kind == "id":
        words = f"is the record {names.get(q['value'], q['value'])}"
    elif kind in ("saved_search", "any_of_saved_search"):
        ids = q.get("saved_search_ids") or [q["saved_search_id"]]
        words = f"is in the Smart View {_say_ids(ids, names)}"
    elif kind == "object_type":
        words = f"is a {_plain(q['object_type'])}"
    else:
        words = "is any record"
    return f"NOT ({words})" if q.get("negate") else words


def _say_field(field, names):
    if field["type"] == "custom_field":
        return names.get(field["custom_field_id"], field["custom_field_id"])
    return f"{_plain(field['object_type'])} {_plain(field['field_name'])}"


def _say_condition(c, names):
    kind = c["type"]
    if kind == "exists":
        return "is set"
    if kind in ("text", "multiple_text"):
        return _say_text(c["mode"], c.get("values") or [c["value"]])
    if kind == "reference":
        return f"is {_say_ids(c['object_ids'], names)}"
    if kind in ("term", "timezone_name", "multiple_numbers"):
        return "is " + " or ".join(f'"{v}"' if isinstance(v, str) else str(v) for v in c["values"])
    if kind == "number_range":
        signs = {"gt": "more than", "gte": "at least", "lt": "less than", "lte": "at most"}
        return "is " + " and ".join(f"{signs[k]} {c[k]}" for k in signs if c.get(k) is not None)
    if kind == "moment_range":
        return "is" + _say_bounds(c)
    if kind == "fixed_date_range":
        signs = {"gt": "after", "gte": "on or after", "lt": "before", "lte": "on or before"}
        return "is " + " and ".join(f"{signs[k]} {c[k]}" for k in signs if c.get(k) is not None)
    if kind == "exact_moment":
        return f"is {_say_moment(c['at'])}"
    if kind == "predefined_relative_date_range":
        return f"is within {_plain(c['value'])}"
    return f"is {str(c['value']).lower()}"


def _say_text(mode, values):
    verb = {"full_words": "contains the words", "phrase": "contains the phrase",
            "beginning_of_words": "has words starting with", "exact_value": "is exactly"}[mode]
    return f"{verb} " + " or ".join(f'"{v}"' for v in values)


def _say_ids(ids, names):
    return " or ".join(names.get(i, i) for i in ids)


def _say_bounds(q):
    words = ""
    if q.get("on_or_after"):
        words += f" on or after {_say_moment(q['on_or_after'])}"
    if q.get("before"):
        words += f"{' and' if words else ''} before {_say_moment(q['before'])}"
    return words


def _say_moment(m):
    kind = m["type"]
    if kind == "now":
        return "now"
    if kind.startswith("fixed"):
        return f"{'the end of ' if m.get('which') == 'end' else ''}{m['value']}"
    if kind == "offset":
        amount = ", ".join(f"{n} {unit if n != 1 else unit[:-1]}" for unit, n in m["offset"].items() if n) or "0 days"
        base = _say_moment(m["moment"]) if m.get("moment") else "now"
        words = f"{amount} {'before' if m['direction'] == 'past' else 'after'} {base}"
        return words + (f" (from the {m['which_day_end']} of the day)" if m.get("which_day_end") else "")
    if kind == "start_end_of_period":
        base = m.get("moment")
        return f"the {m['which']} of the {m['period']}" + (
            f" containing {_say_moment(base)}" if base and base["type"] != "now" else "")
    return f"the {m['which']} of {_plain(m['range'])}"


def _plain(name):
    if name == "task.lead":
        return "task"
    return name.split(".")[-1].replace("_", " ").replace("-", " ") if not name.startswith("status.") else "status"
