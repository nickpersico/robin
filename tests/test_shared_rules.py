"""
Tests for managing Groups, Lead Lists and the Activity Log through the website,
which exercise the shared rules in app/services/.

Run with:  python -m unittest discover -s tests
"""
import atexit
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret")

_DB_FD, _DB_PATH = tempfile.mkstemp(suffix=".sqlite")
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_PATH}"


def _remove_db_file():
    os.close(_DB_FD)
    try:
        os.remove(_DB_PATH)
    except OSError:
        pass


# In a combined run every module shares the first temp DB, so only clean up at exit.
atexit.register(_remove_db_file)

from flask import g  # noqa: E402
from flask.testing import FlaskClient  # noqa: E402

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models.assignment_log import AssignmentLog  # noqa: E402
from app.models.error_log import ErrorLog  # noqa: E402
from app.models.lead_list import LeadList, STATUS_ACTIVE, STATUS_PAUSED  # noqa: E402
from app.models.rotation import Rotation, RotationMember  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import assignment_engine as engine  # noqa: E402
from app.services import lead_lists as rules  # noqa: E402



class Browser(FlaskClient):
    """A test client that never reuses another client's signed-in user."""

    def open(self, *args, **kwargs):
        # The tests' app context outlives each request, and Flask-Login caches
        # the current user on it.
        g.pop("_login_user", None)
        return super().open(*args, **kwargs)


_app = create_app()
_app.test_client_class = Browser

ORG = "orga_one"
OTHER_ORG = "orga_two"
FILTER = {"type": "and", "queries": [{"type": "object_type", "object_type": "lead"}]}


class FakeClose:
    """Stands in for CloseClient in both the routes and the engine."""

    def __init__(self, user=None):
        self.user = user

    def get_active_org_members(self):
        return [
            {"id": "user_a", "email": "a@example.com", "first_name": "Ann", "last_name": "A"},
            {"id": "user_b", "email": "b@example.com", "first_name": "Bo", "last_name": "B"},
            {"id": "user_c", "email": "c@example.com", "first_name": "", "last_name": ""},
        ]

    def get_user_custom_fields(self):
        return [{"id": "cf_owner", "name": "Owner"}]

    def get_workflows(self):
        return [{"id": "seq_1", "name": "Welcome"}]

    def search_leads(self, query, fields=None, sort=None, max_results=None):
        return []


class WebTestCase(unittest.TestCase):
    def setUp(self):
        ctx = _app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.session.remove)
        db.create_all()
        for model in (AssignmentLog, LeadList, RotationMember, Rotation, ErrorLog, User):
            db.session.query(model).delete()
        db.session.commit()

        self.member = self._user("user_a", ORG)
        self.pending = self._user("user_p", ORG, status="pending")
        self.outsider = self._user("user_x", OTHER_ORG)
        db.session.commit()

        for target in ("app.routes.rotations.CloseClient", "app.routes.lead_lists.CloseClient"):
            patcher = mock.patch(target, FakeClose)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(engine, "_get_org_client", return_value=FakeClose())
        patcher.start()
        self.addCleanup(patcher.stop)

        self.web = self.sign_in(self.member)

    def _user(self, close_id, org, **kwargs):
        user = User(close_user_id=close_id, close_org_id=org, email=f"{close_id}@example.com",
                    access_token=f"token-{close_id}", role="member", **kwargs)
        db.session.add(user)
        return user

    def sign_in(self, user):
        client = _app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = user.id
            session["_fresh"] = True
        return client

    def post(self, url, data=None, client=None):
        """POST, then drop cached rows so assertions read what was saved."""
        response = (client or self.web).post(url, data=data or {})
        db.session.expire_all()
        return response

    def make_group(self, members=("user_a", "user_b")):
        self.post("/groups/new", {"name": " SDRs ", "description": " Inbound ",
                                  "member_ids": list(members)})
        return Rotation.query.one()

    def lead_list_form(self, group, **overrides):
        form = {"name": "Demo requests", "filters_json": json.dumps(FILTER),
                "assign_enabled": "1", "rotation_id": group.id, "custom_field_id": "cf_owner"}
        form.update(overrides)
        return form

    def make_lead_list(self, group, **overrides):
        self.post("/lead-lists/new", self.lead_list_form(group, **overrides))
        return LeadList.query.one()

    def log(self, lead_list, lead_id, when=None, member=None):
        row = AssignmentLog(
            queue_id=lead_list.id, close_lead_id=lead_id, close_lead_name=f"Lead {lead_id}",
            rotation_member_id=member.id if member else None,
            close_user_id=member.close_user_id if member else None,
            close_user_name=member.close_user_name if member else None,
            assigned_at=when or datetime.utcnow(),
        )
        db.session.add(row)
        db.session.commit()
        return row


class GroupTests(WebTestCase):
    def roster(self, group):
        return [(m.close_user_id, m.close_user_name, m.position) for m in group.members]

    def test_create_keeps_order_and_names(self):
        group = self.make_group(("user_b", "user_a", "user_c"))
        self.assertEqual((group.name, group.description, group.close_org_id, group.owner_id),
                         ("SDRs", "Inbound", ORG, self.member.id))
        self.assertEqual(self.roster(group), [("user_b", "Bo B", 0), ("user_a", "Ann A", 1),
                                              ("user_c", "c@example.com", 2)])

    def test_create_needs_a_name_and_a_member(self):
        for form, message in (({"name": " ", "member_ids": ["user_a"]}, b"Group name is required."),
                              ({"name": "SDRs"}, b"Select at least one member.")):
            self.assertIn(message, self.post("/groups/new", form).data)
        self.assertEqual(Rotation.query.count(), 0)

    def test_edit_reorders_adds_and_removes_without_losing_history(self):
        group = self.make_group(("user_a", "user_b"))
        lead_list = self.make_lead_list(group)
        kept_id = group.members[1].id
        entry = self.log(lead_list, "lead_1", member=group.members[0])
        group.current_index = 5  # Bo's turn
        db.session.commit()

        self.post(f"/groups/{group.id}/edit",
                  {"name": "AEs", "description": "", "member_ids": ["user_c", "user_b"]})

        self.assertEqual((group.name, group.description, group.current_index), ("AEs", None, 1))
        self.assertEqual([m.close_user_id for m in group.members], ["user_c", "user_b"])
        self.assertEqual(group.members[1].id, kept_id)
        self.assertIsNone(entry.rotation_member_id)
        self.assertEqual(entry.close_user_name, "Ann A")

    def test_whoever_is_next_stays_next(self):
        group = self.make_group(("user_a", "user_b", "user_c"))

        def next_after(turn, members):
            self.post(f"/groups/{group.id}/edit", {"name": "SDRs", "member_ids": ["user_a", "user_b", "user_c"]})
            group.current_index = turn
            db.session.commit()
            self.post(f"/groups/{group.id}/edit", {"name": "SDRs", "member_ids": members})
            return group.next_member().close_user_id
        self.assertEqual(next_after(1, ["user_b", "user_c"]), "user_b")
        self.assertEqual(next_after(1, ["user_a", "user_c"]), "user_c")
        self.assertEqual(next_after(2, ["user_a", "user_b"]), "user_a")
        self.assertEqual(next_after(1, ["user_c", "user_b", "user_a"]), "user_b")

    def test_deleting_a_group_keeps_the_history_of_a_list_deleted_before_it(self):
        group = self.make_group()
        lead_list = self.make_lead_list(group)
        self.log(lead_list, "lead_1", member=group.members[0])
        rules.retire_lead_list(lead_list)
        self.assertEqual(self.web.get(f"/lead-lists/{lead_list.id}").status_code, 404)
        self.assertNotIn(b"Demo requests", self.web.get("/lead-lists/").data)
        self.assertNotIn(b"Demo requests", self.web.get(f"/groups/{group.id}").data)
        self.post(f"/groups/{group.id}/delete")
        self.assertEqual(Rotation.query.count(), 0)
        items = self.web.get("/activity/api").get_json()["items"]
        self.assertEqual([(i["queue_name"], i["queue_deleted"], i["close_user_name"]) for i in items],
                         [("Demo requests", True, "Ann A")])

    def test_delete_removes_its_lead_lists(self):
        group = self.make_group()
        self.make_lead_list(group)
        self.post(f"/groups/{group.id}/delete")
        self.assertEqual((Rotation.query.count(), LeadList.query.count()), (0, 0))

    def test_inline_create(self):
        bad = self.post("/groups/api/create", {"name": "SDRs"})
        self.assertEqual((bad.status_code, bad.json),
                         (400, {"ok": False, "error": "Select at least one member."}))
        good = self.post("/groups/api/create", {"name": "SDRs", "member_ids": ["user_a"]})
        self.assertEqual(good.json, {"ok": True, "group": {"id": Rotation.query.one().id,
                                                           "name": "SDRs"}})


class LeadListTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.group = self.make_group()

    def test_create_with_both_actions(self):
        lead_list = self.make_lead_list(self.group, overwrite_existing="1", workflow_enabled="1",
                                        workflow_id="seq_1", workflow_run_as_user_id="user_c")
        self.assertEqual(
            (lead_list.name, lead_list.close_org_id, lead_list.status, lead_list.filters_json,
             lead_list.rotation_id, lead_list.custom_field_label, lead_list.overwrite_existing,
             lead_list.workflow_name, lead_list.workflow_run_as_user_name),
            ("Demo requests", ORG, STATUS_ACTIVE, FILTER, self.group.id, "Owner", True,
             "Welcome", "c@example.com"))
        self.assertIsNotNone(lead_list.last_checked_at)

    def test_turning_an_action_off_clears_its_settings(self):
        lead_list = self.make_lead_list(self.group)
        self.post(f"/lead-lists/{lead_list.id}/edit", self.lead_list_form(
            self.group, assign_enabled="", overwrite_existing="1",
            workflow_enabled="1", workflow_id="seq_1", workflow_run_as_user_id="user_b"))
        self.assertEqual(
            (lead_list.assign_enabled, lead_list.rotation_id, lead_list.custom_field_id,
             lead_list.custom_field_label, lead_list.overwrite_existing,
             lead_list.workflow_run_as_user_name),
            (False, None, None, None, False, "Bo B"))

    def test_every_problem_is_reported(self):
        page = self.post("/lead-lists/new", {"filters_json": "{nope", "workflow_enabled": "1",
                                             "assign_enabled": "1", "rotation_id": "ro_missing"}).data
        for message in (b"Lead list name is required.", b"Lead filter is not valid JSON.",
                        b"Selected group is invalid.", b"Select a custom field for the assignment.",
                        b"Select a Workflow to trigger."):
            self.assertIn(message, page)
        self.assertEqual(LeadList.query.count(), 0)

    def test_filter_must_be_a_json_object(self):
        for raw in ("null", "[]", '"text"'):
            self.post("/lead-lists/new", self.lead_list_form(self.group, filters_json=raw))
        self.assertEqual(LeadList.query.count(), 0)

    def test_another_orgs_group_is_refused(self):
        other = Rotation(name="Theirs", owner_id=self.outsider.id, close_org_id=OTHER_ORG)
        db.session.add(other)
        db.session.commit()
        page = self.post("/lead-lists/new", self.lead_list_form(other)).data
        self.assertIn(b"Selected group is invalid.", page)

    def test_only_a_filter_change_or_resume_starts_from_now(self):
        lead_list = self.make_lead_list(self.group)
        old = datetime.utcnow() - timedelta(hours=3)

        def restarted_after(url, form=None):
            lead_list.last_checked_at = old
            db.session.commit()
            self.post(f"/lead-lists/{lead_list.id}/{url}", form)
            return lead_list.last_checked_at != old

        self.assertFalse(restarted_after("edit", self.lead_list_form(self.group, name="Renamed")))
        self.assertEqual(lead_list.name, "Renamed")
        self.assertTrue(restarted_after("edit", self.lead_list_form(
            self.group, filters_json='{"type": "and", "queries": []}')))
        self.assertFalse(restarted_after("toggle"))
        self.assertEqual(lead_list.status, STATUS_PAUSED)
        self.assertTrue(restarted_after("toggle"))
        self.assertEqual(lead_list.status, STATUS_ACTIVE)

    def test_delete(self):
        lead_list = self.make_lead_list(self.group)
        self.log(lead_list, "lead_1")
        self.post(f"/lead-lists/{lead_list.id}/delete")
        self.assertEqual((LeadList.query.count(), AssignmentLog.query.count()), (0, 0))


class AccessTests(WebTestCase):
    def test_other_orgs_get_not_found(self):
        group = self.make_group()
        lead_list = self.make_lead_list(group)
        outsider = self.sign_in(self.outsider)
        for url in (f"/groups/{group.id}", f"/lead-lists/{lead_list.id}"):
            self.assertEqual(outsider.get(url).status_code, 404)
            self.assertEqual(self.post(f"{url}/delete", client=outsider).status_code, 404)
        self.assertEqual(outsider.get("/activity/api").json["total"], 0)

    def test_pending_users_can_look_but_not_change(self):
        group = self.make_group()
        lead_list = self.make_lead_list(group)
        pending = self.sign_in(self.pending)
        self.assertEqual(pending.get(f"/lead-lists/{lead_list.id}").status_code, 200)
        self.post(f"/lead-lists/{lead_list.id}/toggle", client=pending)
        self.post(f"/lead-lists/{lead_list.id}/delete", client=pending)
        self.post(f"/groups/{group.id}/delete", client=pending)
        blocked = self.post("/groups/api/create", {"name": "X", "member_ids": ["user_a"]}, pending)
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(Rotation.query.count(), 1)
        self.assertEqual(LeadList.query.one().status, STATUS_ACTIVE)

    def test_sign_out_keeps_the_close_connection(self):
        with mock.patch("requests.post") as close:
            self.web.get("/auth/logout")
        close.assert_not_called()
        db.session.expire_all()
        self.assertEqual(self.member.access_token, "token-user_a")
        self.assertEqual(self.web.get("/lead-lists/").status_code, 302)


class ActivityTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.group = self.make_group()
        self.lead_list = self.make_lead_list(self.group)
        ann, bo = self.group.members
        self.log(self.lead_list, "lead_old", datetime(2026, 1, 10, 12), ann)
        self.log(self.lead_list, "lead_mid", datetime(2026, 1, 11, 23), bo)
        self.log(self.lead_list, "lead_new", datetime(2026, 1, 12, 0), None)

    def leads(self, **params):
        data = self.web.get("/activity/api", query_string=params).json
        return [item["close_lead_id"] for item in data["items"]]

    def test_order_and_paging(self):
        self.assertEqual(self.leads(), ["lead_new", "lead_mid", "lead_old"])
        self.assertEqual(self.leads(sort="asc", limit=2), ["lead_old", "lead_mid"])
        page = self.web.get("/activity/api?limit=2").json
        self.assertEqual((page["total"], page["has_more"], page["next_offset"]), (3, True, 2))

    def test_filters(self):
        self.assertEqual(self.leads(timeframe="custom", date_from="2026-01-11",
                                    date_to="2026-01-11"), ["lead_mid"])
        self.assertEqual(self.leads(timeframe="today"), [])
        self.assertEqual(self.leads(user_ids="user_a,user_zzz"), ["lead_old"])
        self.assertEqual(self.leads(group_ids="ro_missing"), [])
        self.assertEqual(self.leads(lead_list_ids=self.lead_list.id, search="LEAD_M"), ["lead_mid"])

    def test_item_shape(self):
        item = self.web.get("/activity/api?sort=asc").json["items"][0]
        item.pop("id")
        self.assertEqual(item, {
            "assigned_at": "2026-01-10T12:00:00Z", "close_lead_id": "lead_old",
            "close_lead_name": "Lead lead_old", "close_user_name": "Ann A",
            "queue_name": "Demo requests", "queue_id": self.lead_list.id, "queue_deleted": False,
            "rotation_name": "SDRs", "rotation_id": self.group.id,
            "workflow_name": None, "workflow_id": None, "workflow_subscription_id": None,
        })

    def test_page_lists_the_filter_choices(self):
        page = self.web.get("/activity").data
        for text in (b"SDRs", b"Demo requests", b"Ann A", b"Bo B"):
            self.assertIn(text, page)


if __name__ == "__main__":
    unittest.main()
