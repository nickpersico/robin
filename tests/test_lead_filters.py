"""
Tests for turning AI apps' filters and Smart Views into Close searches.

Run with:  python -m unittest discover -s tests
"""
import atexit
import os
import tempfile
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")

# These tests don't use a database, but importing the app settles which one the
# whole test run uses, so point it at a throwaway one.
_DB_FD, _DB_PATH = tempfile.mkstemp(suffix=".sqlite")
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_PATH}"


def _remove_db_file():
    os.close(_DB_FD)
    try:
        os.remove(_DB_PATH)
    except OSError:
        pass


atexit.register(_remove_db_file)

from app.services import filter_preview, lead_filters  # noqa: E402
from app.services.close_api import CloseAPIError  # noqa: E402
from app.services.errors import ValidationError  # noqa: E402

LEAD = {"type": "object_type", "object_type": "lead"}


def field(name, condition, kind="lead", **extra):
    return {"type": "field_condition", "condition": condition, **extra,
            "field": {"type": "regular_field", "object_type": kind, "field_name": name}}


def zero(**given):
    return {**dict.fromkeys(("years", "months", "weeks", "days", "hours", "minutes", "seconds"), 0), **given}


class TranslateTest(unittest.TestCase):
    def one(self, f):
        query = lead_filters.from_filters([f])
        self.assertEqual(query["queries"][0], LEAD)
        self.assertEqual(len(query["queries"]), 2)
        return query["queries"][1]

    def refused(self, f, *words):
        with self.assertRaises(ValidationError) as caught:
            lead_filters.from_filters([f])
        for word in words:
            self.assertIn(word, str(caught.exception))

    def test_each_filter_on_a_field(self):
        cases = [
            ({"filter_type": "text", "field": "name", "text": "Acme"},
             field("name", {"type": "text", "mode": "full_words", "value": "Acme"})),
            ({"filter_type": "text", "field": "name", "text": ["A", "B"], "mode": "phrase"},
             field("name", {"type": "multiple_text", "mode": "phrase", "values": ["A", "B"]})),
            ({"filter_type": "exists", "field": "name", "is_set": True}, field("name", {"type": "exists"})),
            ({"filter_type": "exists", "field": "name", "is_set": False},
             field("name", {"type": "exists"}, negate=True)),
            ({"filter_type": "boolean", "field": "x", "value": False}, field("x", {"type": "boolean", "value": False})),
            ({"filter_type": "term", "field": "x", "values": ["a"]}, field("x", {"type": "term", "values": ["a"]})),
            ({"filter_type": "number", "field": "num_calls", "value": 0},
             field("num_calls", {"type": "number", "value": 0})),
            ({"filter_type": "number", "field": "num_calls", "value": [1, 2]},
             field("num_calls", {"type": "multiple_numbers", "values": [1, 2]})),
            ({"filter_type": "number_range", "field": "num_calls", "gte": 0, "lt": None},
             field("num_calls", {"type": "number_range", "gte": 0})),
            ({"filter_type": "predefined_date_range", "field": "created_at", "range": "last_week"},
             field("date_created", {"type": "predefined_relative_date_range", "value": "last-week"})),
            ({"filter_type": "reference", "field": "status_id", "reference_type": None, "references": ["stat_a"]},
             field("status_id", {"type": "reference", "reference_type": "status.lead", "object_ids": ["stat_a"]})),
            ({"filter_type": "reference", "field": "created_by", "references": ["group_a"],
              "reference_type": "user_or_group"},
             field("created_by", {"type": "reference", "reference_type": "user_or_group", "object_ids": ["group_a"]})),
        ]
        for given, expected in cases:
            self.assertEqual(self.one(given), expected, given)

    def test_custom_fields(self):
        for name in ("cf_abc", "lcf_abc", "custom.cf_abc"):
            found = self.one({"filter_type": "term", "field": name, "values": ["x"]})["field"]
            self.assertEqual(found, {"type": "custom_field", "custom_field_id": name.replace("custom.", "")})

    def test_dates(self):
        def moment(m):
            return self.one({"filter_type": "date_range", "field": "updated_at", "on_or_after": m, "before": None}
                            )["condition"]["on_or_after"]
        period = "start_end_of_predefined_relative_period"
        cases = [
            ({"moment_type": "now"}, {"type": "now"}),
            ({"moment_type": "fixed", "value": "2026-01-31"},
             {"type": "fixed_local_date", "value": "2026-01-31", "which": "start"}),
            ({"moment_type": "fixed", "value": "2026-01-31T09:00:00"},
             {"type": "fixed_local", "value": "2026-01-31T09:00:00"}),
            ({"moment_type": "fixed", "value": "2026-01-31T09:00:00-05:00"},
             {"type": "fixed_utc", "value": "2026-01-31T14:00:00+00:00"}),
            ({"moment_type": "end_of", "range": "this_month"},
             {"type": period, "range": "this-month", "which": "end"}),
            ({"moment_type": "offset_from_now", "direction": "past", "offset": {"days": 7}},
             {"type": "offset", "direction": "past", "offset": zero(days=7), "moment": {"type": "now"},
              "which_day_end": "start"}),
            ({"moment_type": "offset_from_now", "direction": "past", "offset": {"hours": 2}, "which_day_end": "start"},
             {"type": "offset", "direction": "past", "offset": zero(hours=2), "moment": {"type": "now"}}),
            ({"moment_type": "offset_from_range", "direction": "future", "offset": {"hours": 17},
              "range": "today", "which": "start"},
             {"type": "offset", "direction": "future", "offset": zero(hours=17),
              "moment": {"type": period, "range": "today", "which": "start"}}),
        ]
        for given, expected in cases:
            self.assertEqual(moment(given), expected, given)

    def test_related_records(self):
        found = self.one({"filter_type": "has_related", "related_object_type": ["opportunity"], "related_filters": [
            {"filter_type": "reference", "field": "status_id", "references": ["stat_a"]},
            {"filter_type": "exists", "field": "close_at", "is_set": True}]})
        self.assertEqual((found["this_object_type"], found["related_object_type"]), ("lead", "opportunity"))
        status, close_date = found["related_query"]["queries"]
        self.assertEqual(status["condition"]["reference_type"], "status.opportunity")
        self.assertEqual(close_date["field"]["field_name"], "date_won")

        address = self.one({"filter_type": "has_nested", "nested_object_type": "address", "filters": [
            {"filter_type": "text", "field": "state", "text": "New York", "mode": "full_words"}]})
        self.assertEqual(address["related_query"], field(
            "state", {"type": "text", "mode": "full_words", "value": "New York"}, kind="address"))

        either = self.one({"filter_type": "has_related", "related_object_type": ["call", "email"],
                           "related_filters": []})
        self.assertEqual([q["related_object_type"] for q in either["queries"]], ["activity.call", "activity.email"])
        self.assertNotIn("related_query", either["queries"][0])

        phone = self.one({"filter_type": "has_nested", "nested_object_type": "contact_phone", "filters": []})
        self.assertEqual(phone["related_object_type"], "contact")
        self.assertEqual(phone["related_query"]["related_object_type"], "contact_phone")

    def test_groups_and_not(self):
        name = {"filter_type": "exists", "field": "name", "is_set": False}
        self.assertFalse(self.one({"filter_type": "not", "filter": name})["negate"])
        both = self.one({"filter_type": "not", "filter": {"filter_type": "or", "filters": [name, name]}})
        self.assertEqual((both["type"], both["negate"], len(both["queries"])), ("or", True, 2))

    def test_whole_record_filters(self):
        self.assertEqual(self.one({"filter_type": "text", "field": None, "text": "x"}),
                         {"type": "text", "mode": "full_words", "value": "x"})
        self.assertEqual(self.one({"filter_type": "id", "ids": ["lead_a"]}), {"type": "id", "value": "lead_a"})
        self.assertEqual(self.one({"filter_type": "saved_search", "saved_search_ids": ["save_a"]}),
                         {"type": "any_of_saved_search", "saved_search_ids": ["save_a"]})
        self.assertEqual(self.one({"filter_type": "in_status", "status_ids": ["stat_a"], "before": {
            "moment_type": "now"}}), {"type": "in_status", "status_ids": ["stat_a"], "before": {"type": "now"}})

    def test_refuses_what_it_cannot_carry_over(self):
        self.refused({"filter_type": "reference", "field": "user_id", "references": ["CURRENT_USER"]}, "who is looking")
        self.refused({"filter_type": "local_time", "field": "timezone_id", "before": "17:00"}, "time of day")
        self.refused({"filter_type": "slice", "which": 1, "all": 4}, "'slice'")
        self.refused({"filter_type": "brand_new"}, "filters[0]", "'brand_new'")
        self.refused({"filter_type": "term", "field": "x", "values": ["a"], "boost": 2}, "boost")
        self.refused({"filter_type": "term", "field": "x", "values": []}, "values")
        self.refused({"filter_type": "text", "field": "name", "text": " "}, "isn't empty")
        self.refused({"filter_type": "date_range", "field": "created_at"}, "on_or_after")
        self.refused({"filter_type": "date_range", "field": "created_at", "before": {
            "moment_type": "fixed", "value": "soon"}}, "before", "YYYY-MM-DD")
        self.refused({"filter_type": "number_range", "field": "x"}, "number")
        self.refused({"filter_type": "number", "field": "x", "value": True}, "number")
        self.refused({"filter_type": "reference", "field": "x", "references": ["weird_1"]}, "reference_type")
        self.refused({"filter_type": "term", "field": "Name; drop", "values": ["a"]}, "isn't a name")
        self.refused({"filter_type": "or", "filters": []}, "filters")
        self.refused({"filter_type": "timezone", "field": "timezone_id", "values": ["ET"]}, "contact's")
        self.refused({"filter_type": "has_related", "related_object_type": ["contact"], "related_filters": [
            {"filter_type": "has_related", "related_object_type": ["call"], "related_filters": []}]}, "from a contact")
        self.refused("nope", "filter_type")
        for name, use in (("primary_email", "contact_email"), ("phone", "contact_phone")):
            self.refused({"filter_type": "has_related", "related_object_type": ["contact"], "related_filters": [
                {"filter_type": "exists", "field": name, "is_set": True}]}, use)

    def test_refuses_dates_with_parts_that_would_be_ignored(self):
        for moment, word in (({"moment_type": "now", "direction": "past", "offset": {"days": 7}}, "offset"),
                             ({"moment_type": "start_of", "range": "today", "offset": {"days": 7}}, "offset"),
                             ({"moment_type": "offset_from_range", "range": "today", "which": "start",
                               "direction": "past", "offset": {}, "which_day_end": "end"}, "which_day_end")):
            self.refused({"filter_type": "date_range", "field": "created_at", "on_or_after": moment}, word)

    def test_wrong_kinds_of_value_are_refused_clearly(self):
        for bad in ({"filter_type": ["and"]}, {"filter_type": {}},
                    {"filter_type": "has_related", "related_object_type": [["call"]], "related_filters": []},
                    {"filter_type": "has_nested", "nested_object_type": {}, "filters": []},
                    {"filter_type": "date_range", "field": "created_at", "before": {"moment_type": []}},
                    {"filter_type": "term", "field": "x", "values": [{}]}):
            self.refused(bad, "filter")
        for bad in ({"type": ["and"]}, field("name", {"type": []}), {"type": "and", "queries": "x"}):
            with self.assertRaises(ValidationError):
                lead_filters.from_query(bad)

    def test_names_the_part_that_is_wrong(self):
        self.refused({"filter_type": "and", "filters": [
            {"filter_type": "exists", "field": "name", "is_set": True},
            {"filter_type": "reference", "field": "user_id", "references": ["CURRENT_USER"]}]},
            "filters[0] (and).filters[1] (reference on user_id)")

    def test_too_large(self):
        deep = {"filter_type": "exists", "field": "name", "is_set": True}
        for _ in range(100):
            deep = {"filter_type": "not", "filter": deep}
        self.refused(deep, "nested too deeply")
        with self.assertRaises(ValidationError):
            lead_filters.from_filters([{"filter_type": "exists", "field": "name", "is_set": True}] * 501)


class SearchFormatTest(unittest.TestCase):
    name = field("name", {"type": "exists"})

    def test_always_limited_to_leads(self):
        expected = {"type": "and", "queries": [LEAD, self.name]}
        for given in (self.name, {"type": "and", "queries": [self.name]}, expected,
                      {"query": expected, "limit": None, "sort": []}):
            self.assertEqual(lead_filters.from_filters(given), expected)
        self.assertEqual(lead_filters.from_filters([self.name]), expected)

    def test_nested_and_groups_become_one_list(self):
        nested = {"type": "and", "queries": [LEAD, {"type": "and", "queries": [
            self.name, {"type": "and", "queries": []}, {"type": "and", "queries": [self.name]}]}]}
        self.assertEqual(lead_filters.from_query(nested)["queries"], [LEAD, self.name, self.name])
        related = {"type": "has_related", "this_object_type": "lead", "related_object_type": "contact",
                   "related_query": {"type": "and", "queries": []}}
        self.assertEqual(lead_filters.from_query(related)["queries"], [LEAD, related])
        self.assertEqual(lead_filters.describe(lead_filters.from_query(related)), "has a related contact")

    def test_a_negated_group_stays_whole(self):
        group = {"type": "and", "negate": True, "queries": [self.name, self.name]}
        self.assertEqual(lead_filters.from_query(group)["queries"], [LEAD, group])

    def test_refuses(self):
        me = field("user_id", {"type": "current_user"}, "opportunity")
        for bad, word in (
            ({"type": "object_type", "object_type": "contact"}, "contact"),
            ({"type": "has_related", "this_object_type": "lead", "related_object_type": "opportunity",
              "related_query": me}, "who is looking"),
            ({"type": "has_related", "this_object_type": "lead", "related_object_type": "contact", "limit": 3}, "limit"),
            ({"type": "mystery"}, "mystery"),
            ({"type": "and", "queries": [LEAD, {"type": "object_type", "object_type": "contact"}]}, "contact records"),
            (field("title", {"type": "exists"}, "contact"), "about a contact"),
            ({"type": "has_related", "this_object_type": "contact", "related_object_type": "lead"}, "about a contact"),
            (field("user_id", {"type": "reference", "reference_type": "user", "object_ids": ["CURRENT_USER"]}),
             "who is looking"),
            ({"type": "or", "queries": []}, "empty"),
            (field("date_created", {"type": "moment_range", "after": "2026-01-01"}), "after"),
            ({}, "None"), ([], "object"),
        ):
            with self.assertRaises(ValidationError) as caught:
                lead_filters.from_query(bad)
            self.assertIn(word, str(caught.exception))

    def test_plain_words(self):
        query = lead_filters.from_filters([
            {"filter_type": "reference", "field": "status_id", "references": ["stat_a", "stat_b"]},
            {"filter_type": "exists", "field": "cf_o", "is_set": False},
            {"filter_type": "has_nested", "nested_object_type": "address", "filters": [
                {"filter_type": "text", "field": "state", "text": "CA", "mode": "exact_value"}]},
            {"filter_type": "date_range", "field": "created_at", "on_or_after": {
                "moment_type": "offset_from_now", "direction": "past", "offset": {"days": 1}}}])
        self.assertEqual(
            lead_filters.describe(query, {"stat_a": "New", "cf_o": "Owner"}),
            'lead status id is New or stat_b AND NOT (Owner is set) AND has a related address where (address state '
            'is exactly "CA") AND lead date created is on or after 1 day before now (from the start of the day)')
        self.assertEqual(lead_filters.describe(lead_filters.from_filters([])), "every lead")

        def related(kind, *filters):
            return lead_filters.describe(lead_filters.from_filters([
                {"filter_type": "has_related", "related_object_type": [kind], "related_filters": list(filters)}]))
        self.assertEqual(related("task", {"filter_type": "text", "field": "text", "text": "demo"}),
                         'has a related task where (task text contains the words "demo")')
        value = {"filter_type": "number_range", "field": "value", "gte": 100000}
        won = {"filter_type": "term", "field": "status_type", "values": ["won"]}
        self.assertEqual(related("opportunity", value, won), "has a related opportunity where (opportunity value "
                         'is at least 100000 (in cents) AND opportunity status type is "won")')


class FakeClose:
    """Holds 100 leads. ``counts`` maps a field name to how many of them have it."""
    counts = {"name": 100, "rare": 7}

    def __init__(self, view=None, **views):
        self.view, self.views = view, views

    def find_leads(self, query, limit=0):
        named = [q["field"]["field_name"] for q in lead_filters.conditions(query)]
        if "bad" in named:
            raise CloseAPIError('POST /data/search/ failed: HTTP 400 — {"error": "no field bad"}', 400)
        total = min([self.counts.get(n, 3) for n in named], default=100)
        return total, [{"id": "lead_a", "display_name": "Acme", "date_created": "2026-01-01"}][:limit]

    def get_smart_view(self, smart_view_id):
        found = self.views.get(smart_view_id, self.view)
        if found is None:
            raise CloseAPIError("missing", 404)
        return found


class PreviewTest(unittest.TestCase):
    rare = {"filter_type": "exists", "field": "rare", "is_set": True}
    name = {"filter_type": "exists", "field": "name", "is_set": True}

    def preview(self, *filters):
        close = FakeClose()
        return filter_preview.preview(close, filter_preview.load_filter(close, list(filters))[0])

    def test_counts(self):
        found = self.preview(self.rare)
        self.assertEqual((found["matches_now"], found["created_in_last_7_days"], found["all_leads"]), (7, 3, 100))
        self.assertFalse(found["matches_every_lead"])

    def test_points_out_filters_that_do_nothing(self):
        self.assertTrue(self.preview()["matches_every_lead"])
        self.assertTrue(self.preview(self.name)["matches_every_lead"])
        found = self.preview(self.name, self.rare)
        self.assertEqual((found["parts_that_exclude_nothing"], found["parts_not_checked"]), (["lead name is set"], []))
        nested = self.preview({"filter_type": "and", "filters": [self.name, self.rare]})
        self.assertEqual(nested["parts_that_exclude_nothing"], ["lead name is set"])
        self.assertEqual(len(self.preview(*[self.rare] * 7)["parts_not_checked"]), 2)

    def test_a_failed_part_check_keeps_the_preview(self):
        class Tired(FakeClose):
            calls = 0

            def find_leads(self, query, limit=0):
                self.calls += 1
                if self.calls > 4:
                    raise CloseAPIError("slow down", 429)
                return super().find_leads(query, limit)
        query, _ = filter_preview.load_filter(Tired(), [self.rare, self.rare])
        found = filter_preview.preview(Tired(), query)
        self.assertEqual((found["matches_now"], len(found["parts_not_checked"])), (7, 1))

    def test_smart_views_inside_filters_are_copied(self):
        rare = field("rare", {"type": "exists"})

        def view(query, **extra):
            return {"type": "lead", "name": "V", "is_user_dependent": None, "s_query": {"query": query}, **extra}

        def uses(view_id):
            return {"type": "saved_search", "saved_search_id": view_id}

        def load(close, view_id="save_a"):
            return filter_preview.load_filter(close, [
                {"filter_type": "not", "filter": {"filter_type": "saved_search", "saved_search_ids": [view_id]}}])
        close = FakeClose(save_a=view(uses("save_b")), save_b=view(rare))
        query, notes = load(close)
        self.assertNotIn("saved_search", str(query))
        self.assertIn("NOT", lead_filters.describe(query))
        self.assertIn("rare", str(query))
        self.assertEqual(len(notes), 1)

        me = field("user_id", {"type": "current_user"})
        for close, word in ((FakeClose(save_a=view(me)), "who is looking"),
                            (FakeClose(save_a=view(rare, s_query=None)), "older search format"),
                            (FakeClose(save_a=view(uses("save_a"))), "refers back to itself"),
                            (FakeClose(save_a=view(rare, type="contact")), "list leads")):
            with self.assertRaisesRegex(ValidationError, word):
                load(close)

    def test_passes_on_why_close_refused(self):
        with self.assertRaisesRegex(ValidationError, "no field bad"):
            self.preview({"filter_type": "exists", "field": "bad", "is_set": True})

    def test_smart_views(self):
        rare = field("rare", {"type": "exists"})
        good = {"type": "lead", "name": "Rare", "s_query": {"query": rare, "results_limit": 5}}
        query, notes = filter_preview.load_filter(FakeClose(good), smart_view_id="save_a")
        self.assertEqual(lead_filters.conditions(query), [rare])
        self.assertEqual(len(notes), 2)
        for change, word in (({"type": "contact"}, "leads"), ({"is_user_dependent": True}, "who is looking"),
                             ({"s_query": {}}, "older search format")):
            with self.assertRaisesRegex(ValidationError, word):
                filter_preview.load_filter(FakeClose({**good, **change}), smart_view_id="save_a")
        with self.assertRaisesRegex(ValidationError, "who is looking"):
            filter_preview.load_filter(FakeClose({**good, "is_user_dependent": True}), [
                {"filter_type": "saved_search", "saved_search_ids": ["save_a"]}])
        for bad in ("save_a/../../me", "nope", "save_missing"):
            with self.assertRaises(ValidationError):
                filter_preview.load_filter(FakeClose(), smart_view_id=bad)
        for both in ((None, None), ([], "save_a")):
            with self.assertRaisesRegex(ValidationError, "either"):
                filter_preview.load_filter(FakeClose(good), *both)


if __name__ == "__main__":
    unittest.main()
