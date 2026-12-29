"""
Two checks of the same Lead List must never overlap, or both could act on the
same lead.

Runs on SQLite by default. Set TEST_DATABASE_URL to a throwaway Postgres (see
test_token_refresh_concurrency.py) and run this module on its own to test the
Postgres lock that production uses:

    TEST_DATABASE_URL=postgresql://... python -m unittest tests.test_poll_lock -v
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
from app.models.assignment_log import AssignmentLog  # noqa: E402
from app.models.lead_list import LeadList  # noqa: E402
from app.models.rotation import Rotation, RotationMember  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import assignment_engine as engine  # noqa: E402
from app.services.poll_lock import lead_list_lock  # noqa: E402

_app = create_app()


class SlowClose:
    """One new lead matches. assign_lead blocks until the test lets it finish."""

    def __init__(self):
        self.assigning = threading.Event()
        self.finish = threading.Event()
        self.assigned = []

    def get_active_org_members(self):
        return [{"id": "user_a"}, {"id": "user_b"}]

    def search_leads(self, query, fields=None, sort=None, max_results=None):
        # The field stays unset, as if Close's search index hadn't caught up.
        return [{"id": "lead_1", "display_name": "Lead 1",
                 "date_created": datetime.utcnow().isoformat() + "+00:00"}]

    def assign_lead(self, lead_id, custom_field_id, user_id):
        self.assigned.append((lead_id, user_id))
        self.assigning.set()
        self.finish.wait(timeout=10)


class PollLockTest(unittest.TestCase):
    def setUp(self):
        ctx = _app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.session.remove)
        db.create_all()
        for model in (AssignmentLog, LeadList, RotationMember, Rotation, User):
            db.session.query(model).delete()

        owner = User(close_user_id="user_a", close_org_id="orga_lock",
                     email="a@example.com", access_token="tok")
        db.session.add(owner)
        db.session.flush()
        group = Rotation(name="Team", owner_id=owner.id, close_org_id="orga_lock")
        db.session.add(group)
        db.session.flush()
        for position, uid in enumerate(("user_a", "user_b")):
            db.session.add(RotationMember(rotation_id=group.id, close_user_id=uid,
                                          close_user_name=uid, position=position))
        lead_list = LeadList(name="List", status="active", close_org_id="orga_lock",
                             rotation_id=group.id, filters_json={"type": "and", "queries": []},
                             custom_field_id="cf_owner",
                             last_checked_at=datetime.utcnow() - timedelta(minutes=5))
        db.session.add(lead_list)
        db.session.commit()
        self.list_id = lead_list.id
        db.session.remove()

        self.close = SlowClose()
        patcher = mock.patch.object(engine, "_get_org_client", return_value=self.close)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _start_poll(self):
        results = []

        def run():
            with _app.app_context():
                results.append(engine.poll_queue(self.list_id))

        thread = threading.Thread(target=run)
        thread.start()
        return thread, results

    def test_overlapping_check_is_skipped(self):
        thread, results = self._start_poll()
        try:
            self.assertTrue(self.close.assigning.wait(timeout=10))
            self.assertEqual(engine.poll_queue(self.list_id),
                             {"skipped": True, "reason": "already_running"})
        finally:
            self.close.finish.set()
            thread.join(timeout=10)
        self.assertEqual(results[0]["assigned"], 1)
        self.assertEqual(self.close.assigned, [("lead_1", "user_a")])

    def test_next_check_sees_the_finished_ones_work(self):
        # Load the rows first, the way a "Check now" request does.
        lead_list = db.session.get(LeadList, self.list_id)
        self.assertEqual(lead_list.rotation.current_index, 0)
        db.session.expire_on_commit = False
        db.session.commit()

        self.close.finish.set()
        thread, results = self._start_poll()
        thread.join(timeout=10)
        self.assertEqual(results[0]["assigned"], 1)

        self.assertEqual(engine.poll_queue(self.list_id)["assigned"], 0)
        self.assertEqual(self.close.assigned, [("lead_1", "user_a")])
        self.assertEqual(lead_list.rotation.current_index, 1)

    def test_lock_is_per_list_and_released_after_an_error(self):
        with self.assertRaises(RuntimeError):
            with lead_list_lock("qu_one") as first:
                with lead_list_lock("qu_one") as again, lead_list_lock("qu_two") as other:
                    self.assertEqual((first, again, other), (True, False, True))
                raise RuntimeError("boom")
        with lead_list_lock("qu_one") as after:
            self.assertTrue(after)


if __name__ == "__main__":
    unittest.main()
