"""
Someone may edit a Group or Lead List while a check of it is running. What the
check already did must be kept, and it must not act on leads it no longer should.

Runs on SQLite by default. To test with Postgres, set TEST_DATABASE_URL to a
throwaway database and run this module on its own:

    TEST_DATABASE_URL=postgresql://... python -m unittest tests.test_edits_during_check
"""
import atexit
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret")

if os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
else:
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

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import AssignmentLog, LeadList, Rotation, RotationMember, User  # noqa: E402
from app.services import assignment_engine as engine, groups, lead_lists  # noqa: E402
from app.services.close_api import CloseAPIError  # noqa: E402
from app.services.errors import ValidationError  # noqa: E402

_app = create_app()
FILTER = {"type": "and", "queries": []}


class FakeClose:
    """Every lead created since the date asked for matches. ``meanwhile`` runs once, during the first assignment."""

    def __init__(self):
        self.leads, self.assigned, self.meanwhile, self.search_fails = {}, [], None, False

    def get_active_org_members(self):
        return [{"id": f"user_{x}"} for x in "abc"]

    def search_leads(self, query, fields=None, sort=None, max_results=None):
        if self.search_fails:
            raise CloseAPIError("down", 503)
        since = query["queries"][-1]["condition"]["on_or_after"]["value"]
        found = [{"id": i, "display_name": i, "date_created": at.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")}
                 for i, at in self.leads.items()]
        return sorted((l for l in found if l["date_created"] >= since), key=lambda l: l["date_created"])

    def assign_lead(self, lead_id, field_id, user_id):
        self.assigned.append((lead_id, user_id))
        change, self.meanwhile = self.meanwhile, None
        if change:
            errors = []

            def run():
                with _app.app_context():
                    try:
                        change()
                    except Exception as e:
                        errors.append(e)
            thread = threading.Thread(target=run)
            thread.start()
            thread.join(timeout=20)
            if errors or thread.is_alive():
                raise AssertionError(f"The edit failed or had to wait: {errors}")


class EditsDuringCheckTest(unittest.TestCase):
    def setUp(self):
        ctx = _app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.session.remove)
        db.create_all()
        for model in (AssignmentLog, LeadList, RotationMember, Rotation, User):
            db.session.query(model).delete()
        owner = User(close_user_id="user_a", close_org_id="orga_e", email="a@example.com", access_token="t")
        db.session.add(owner)
        db.session.flush()
        group = Rotation(name="Team", owner_id=owner.id, close_org_id="orga_e")
        db.session.add(group)
        db.session.flush()
        for position, x in enumerate("abc"):
            db.session.add(RotationMember(rotation_id=group.id, close_user_id=f"user_{x}",
                                          close_user_name=x, position=position))
        self.group_id = group.id
        self.list_id = self._list()
        self.close = FakeClose()
        self.now = datetime.utcnow()
        self.close.leads = {f"lead_{n}": self.now - timedelta(minutes=4 - n) for n in (1, 2, 3)}
        patcher = mock.patch.object(engine, "_get_org_client", return_value=self.close)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _list(self):
        row = LeadList(name="List", status="active", close_org_id="orga_e", rotation_id=self.group_id,
                       filters_json=FILTER, custom_field_id="cf_owner", overwrite_existing=True,
                       last_checked_at=datetime.utcnow() - timedelta(minutes=5))
        db.session.add(row)
        db.session.commit()
        return row.id

    def group(self):
        return db.session.get(Rotation, self.group_id)

    def lead_list(self):
        return db.session.get(LeadList, self.list_id)

    def set_members(self, *members):
        groups.update_group(self.group(), "Team", "", [f"user_{m}" for m in members], [])

    def check(self):
        result = engine.poll_queue(self.list_id)
        db.session.expire_all()
        return result

    def logged(self):
        rows = AssignmentLog.query.order_by(AssignmentLog.close_lead_id).all()
        return [(r.close_lead_id, r.close_user_id) for r in rows]

    def test_taking_out_the_person_who_just_got_a_lead(self):
        self.close.meanwhile = lambda: self.set_members("b", "c")
        self.assertEqual(self.check()["assigned"], 3)
        self.assertEqual(self.close.assigned, [("lead_1", "user_a"), ("lead_2", "user_b"), ("lead_3", "user_c")])
        self.assertEqual(self.logged(), self.close.assigned)
        self.assertIsNone(AssignmentLog.query.filter_by(close_lead_id="lead_1").one().rotation_member_id)
        self.assertEqual(self.check()["assigned"], 0)

    def test_reordering_does_not_give_someone_two_leads_in_a_row(self):
        self.close.meanwhile = lambda: self.set_members("c", "a", "b")
        self.check()
        self.assertEqual([who for _, who in self.close.assigned], ["user_a", "user_b", "user_c"])

    def test_pausing_stops_it_and_keeps_what_it_did(self):
        self.close.meanwhile = lambda: lead_lists.pause_lead_list(self.lead_list())
        self.check()
        self.assertEqual(self.logged(), [("lead_1", "user_a")])

    def test_starting_again_stops_it_and_keeps_the_new_start(self):
        def pause_and_resume():
            lead_lists.pause_lead_list(self.lead_list())
            lead_lists.resume_lead_list(self.lead_list())

        self.close.meanwhile = pause_and_resume
        self.check()
        self.assertEqual(self.logged(), [("lead_1", "user_a")])
        self.assertGreaterEqual(self.lead_list().last_checked_at, self.now)
        self.assertEqual(self.check()["assigned"], 0)

    def test_deleting_the_list_but_keeping_its_history(self):
        self.close.meanwhile = lambda: lead_lists.retire_lead_list(self.lead_list())
        self.check()
        self.assertEqual((self.logged(), self.lead_list().status), ([("lead_1", "user_a")], "deleted"))

    def test_a_deleted_list_can_not_be_brought_back(self):
        lead_list = self.lead_list()
        lead_lists.pause_lead_list(lead_list)
        self.assertEqual(lead_list.status, "paused")
        LeadList.query.update({"status": "deleted"}, synchronize_session=False)
        with self.assertRaises(ValidationError):
            lead_lists.resume_lead_list(lead_list)
        self.assertEqual(lead_list.status, "deleted")

    def test_deleting_the_list_stops_it(self):
        self.close.meanwhile = lambda: lead_lists.delete_lead_list(self.lead_list())
        self.check()
        self.assertEqual(len(self.close.assigned), 1)

    def test_a_restart_ignores_earlier_leads_even_if_close_is_down(self):
        lead_lists.pause_lead_list(self.lead_list())
        self.close.search_fails = True
        lead_lists.resume_lead_list(self.lead_list())
        self.close.search_fails = False
        self.close.leads["lead_new"] = datetime.utcnow() + timedelta(seconds=1)
        self.check()
        self.assertEqual(self.logged(), [("lead_new", "user_a")])

    def test_one_failing_list_does_not_stop_the_others(self):
        others = [self._list(), self._list()]
        polled = []

        def poll(list_id):
            polled.append(list_id)
            db.session.add(AssignmentLog(id="al_same", queue_id=list_id, close_lead_id="x"))
            db.session.flush()
            db.session.add(AssignmentLog(id="al_same", queue_id=list_id, close_lead_id="x"))
            db.session.flush()
        with mock.patch.object(engine, "poll_queue", poll):
            engine.poll_all_queues()
        self.assertEqual(sorted(polled), sorted([self.list_id, *others]))


if __name__ == "__main__":
    unittest.main()
