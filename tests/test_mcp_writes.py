"""
Tests for the MCP tools that change Groups and Lead Lists: who may use them,
what they save, and that repeats and mistakes are safe.

Run with:  python -m unittest discover -s tests
"""
import asyncio
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

# Sets up the throwaway database, so it comes before anything from the app.
from test_mcp import READ_TOOLS, FakeClose, McpTestCase, _app  # isort: skip

from app.extensions import db
from app.mcp import runner
from app.mcp.endpoint import McpEndpoint
from app.models import LeadList, McpToolCall, Rotation, User
from app.services import assignment_engine as engine
from app.services.close_api import CloseAPIError

WRITE_TOOLS = ["check_lead_list_now", "create_group", "create_lead_list", "delete_group", "delete_lead_list",
               "pause_lead_list", "resume_lead_list", "update_group", "update_lead_list"]
INBOUND = [{"filter_type": "term", "field": "cf_source", "values": ["Inbound"]}]
WEEKS_AGO = datetime(2026, 1, 1)


class WriteTestCase(McpTestCase):
    def setUp(self):
        patcher = mock.patch.dict(_app.config, MCP_WRITES_ENABLED=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        runner._recent_changes.clear()
        self.writer = self.connect(self.ann, "robin.read robin.write")
        self.assign = {"group_id": self.group.id, "field_id": "cf_owner"}
        for target, name, value in (
            (FakeClose, "get_workflows", lambda _self: [{"id": "seq_1", "name": "Welcome"}]),
            (engine, "_get_org_client", lambda _org: mock.Mock(search_leads=lambda *a, **k: [{"id": "lead_new"}])),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, tool, **arguments):
        return self.call(tool, self.writer, **arguments)

    def assertRefused(self, answer, text):
        self.assertIsInstance(answer, str, answer)
        self.assertIn(text, answer)

    def members(self, group=None):
        return [m.close_user_id for m in (group or self.group).members]


class WriteAccessTest(WriteTestCase):
    def test_only_connections_that_agreed_to_changes_see_the_tools(self):
        def names(token):
            return sorted(t["name"] for t in self.rpc("tools/list", token=token)["tools"])
        self.assertEqual(names(self.ann_token), READ_TOOLS)
        self.assertEqual(names(self.writer), sorted(READ_TOOLS + WRITE_TOOLS))
        self.call("delete_lead_list", self.ann_token, lead_list_id=self.demos.id)
        self.assertEqual(self.demos.status, "active")

    def test_tools_describe_what_they_do(self):
        tools = {t["name"]: t for t in self.rpc("tools/list", token=self.writer)["tools"]}
        destructive = [n for n in WRITE_TOOLS if tools[n]["annotations"]["destructiveHint"]]
        reaching = [n for n in tools if tools[n]["annotations"]["openWorldHint"]]
        self.assertEqual(sorted(reaching), ["check_lead_list_now", "create_lead_list", "resume_lead_list",
                                            "update_lead_list"])
        self.assertEqual(destructive, ["delete_group", "delete_lead_list", "update_group", "update_lead_list"])
        for name in WRITE_TOOLS:
            self.assertFalse(tools[name]["annotations"]["readOnlyHint"], name)
            for argument, schema in tools[name]["inputSchema"]["properties"].items():
                self.assertIn("description", schema, f"{name}.{argument}")
        self.assertIn("start_now", tools["create_lead_list"]["inputSchema"]["required"])

    def test_off_switch(self):
        with mock.patch.dict(_app.config, MCP_WRITES_ENABLED=False):
            self.assertRefused(self.write("pause_lead_list", lead_list_id=self.demos.id), "isn't accepting changes")
            self.endpoint = McpEndpoint(_app)
            names = [t["name"] for t in self.rpc("tools/list", token=self.writer)["tools"]]
            self.assertEqual(sorted(names), READ_TOOLS)
        self.assertEqual(self.demos.status, "active")

    def test_people_waiting_for_approval_can_only_look(self):
        self.ann.status = "pending"
        self.assertRefused(self.write("pause_lead_list", lead_list_id=self.demos.id), "waiting for approval")
        self.assertIn("groups", self.write("list_groups"))
        self.assertEqual(self.demos.status, "active")

    def test_other_organizations_are_out_of_reach(self):
        for tool, args in (
            ("update_group", {"group_id": self.foreign_group.id, "name": "Mine"}),
            ("delete_group", {"group_id": self.foreign_group.id}),
            ("update_lead_list", {"lead_list_id": self.foreign_list.id, "name": "Mine"}),
            ("pause_lead_list", {"lead_list_id": self.foreign_list.id}),
            ("resume_lead_list", {"lead_list_id": self.foreign_list.id}),
            ("check_lead_list_now", {"lead_list_id": self.foreign_list.id}),
            ("delete_lead_list", {"lead_list_id": self.foreign_list.id}),
            ("create_lead_list", {"name": "New", "start_now": True, "filters": INBOUND,
                                  "assign_lead": {**self.assign, "group_id": self.foreign_group.id}}),
            ("update_lead_list", {"lead_list_id": self.demos.id, "assign_lead": {"group_id": self.foreign_group.id}}),
        ):
            self.assertRefused(self.write(tool, **args), "There is no")
        self.assertEqual((self.foreign_group.name, self.foreign_list.name, self.foreign_list.status),
                         ("Secret group", "Secret list", "active"))
        self.assertEqual(self.demos.rotation_id, self.group.id)
        self.assertEqual(LeadList.query.count(), 3)
        # A name that is only taken elsewhere is free, and says nothing about it.
        self.assertTrue(self.write("create_group", name="Secret group", member_ids=["user_a"])["changed"])

    def test_access_taken_away_while_waiting_on_close(self):
        def suspended_meanwhile(_self):
            User.query.filter_by(id=self.ann.id).update({"status": "suspended"})
            db.session.commit()
            return [{"id": "user_a", "email": "a@example.com"}]
        with mock.patch.object(FakeClose, "get_active_org_members", suspended_meanwhile):
            self.assertRefused(self.write("create_group", name="AEs", member_ids=["user_a"]), "has ended")
        self.assertEqual(Rotation.query.filter_by(name="AEs").count(), 0)

    def test_unknown_arguments_are_refused(self):
        for tool, args in (("update_lead_list", {"lead_list_id": self.demos.id, "name": "X", "status": "paused"}),
                           ("update_group", {"group_id": self.group.id, "name": "X", "members": ["user_a"]}),
                           ("list_groups", {"serch": "x"})):
            self.assertRefused(self.write(tool, **args), "not permitted")
        self.assertEqual((self.demos.name, self.group.name), ("Demos", "SDRs"))
        for tool in self.rpc("tools/list", token=self.writer)["tools"]:
            self.assertIs(tool["inputSchema"]["additionalProperties"], False)

    def test_changes_have_their_own_limit(self):
        with mock.patch.object(runner, "CHANGES_PER_MINUTE", 1):
            self.write("pause_lead_list", lead_list_id=self.demos.id)
            self.assertRefused(self.write("resume_lead_list", lead_list_id=self.demos.id), "1 changes a minute")
            self.assertIn("groups", self.write("list_groups"))

    def test_changes_are_recorded(self):
        made = self.write("create_group", name="AEs", member_ids=["user_a"])["group"]["id"]
        self.write("delete_group", group_id=made)
        self.write("delete_group", group_id=self.group.id)
        rows = McpToolCall.query.order_by(McpToolCall.called_at).all()
        self.assertEqual([(r.tool, r.record_id, r.outcome) for r in rows], [
            ("create_group", made, "ok"), ("delete_group", made, "ok"), ("delete_group", self.group.id, "refused")])


class GroupToolsTest(WriteTestCase):
    def test_create(self):
        made = self.write("create_group", name=" AEs ", member_ids=["user_b", "user_a", "user_b"], description="West")
        self.assertTrue(made["changed"])
        group = db.session.get(Rotation, made["group"]["id"])
        self.assertEqual((group.name, group.description, group.close_org_id, self.members(group)),
                         ("AEs", "West", "orga_one", ["user_b", "user_a"]))
        self.assertEqual(group.members[0].close_user_name, "Bo B")

        again = self.write("create_group", name="aes", member_ids=["user_a"])
        self.assertEqual((again["changed"], again["group"]["id"]), (False, group.id))
        self.assertEqual(self.members(group), ["user_b", "user_a"])
        self.assertEqual(Rotation.query.filter_by(close_org_id="orga_one").count(), 2)

    def test_create_needs_real_people_and_a_name(self):
        self.assertRefused(self.write("create_group", name="AEs", member_ids=["user_gone"]), "list_close_options")
        self.assertRefused(self.write("create_group", name=" ", member_ids=["user_a"]), "can't be empty")
        self.assertRefused(self.write("create_group", name="AEs", member_ids=[]), "member_ids")
        self.assertEqual(Rotation.query.filter_by(close_org_id="orga_one").count(), 1)

    def test_update_changes_only_what_is_sent(self):
        self.group.description = "Inbound"
        self.group.current_index = 1
        self.assertTrue(self.write("update_group", group_id=self.group.id, name="Reps")["changed"])
        self.assertEqual((self.group.name, self.group.description, self.members(), self.group.current_index),
                         ("Reps", "Inbound", ["user_a", "user_b"], 1))

        answer = self.write("update_group", group_id=self.group.id, remove_member_ids=["user_a"])
        self.assertIn("already have stay theirs", answer["what_happened"])
        self.assertEqual((self.members(), answer["group"]["next_up"]["close_user_id"]), (["user_b"], "user_b"))

        self.write("update_group", group_id=self.group.id, add_member_ids=["user_a"],
                   member_order=["user_a", "user_b"], description="")
        self.assertEqual((self.members(), self.group.description), (["user_a", "user_b"], None))

    def test_repeating_an_update_is_safe(self):
        for changed in (True, False):
            answer = self.write("update_group", group_id=self.group.id, remove_member_ids=["user_b"])
            self.assertEqual((answer["changed"], self.members()), (changed, ["user_a"]))
        self.assertIn("Not in this Group, so not taken out: user_b", answer["what_happened"])
        for changed in (True, False):
            answer = self.write("update_group", group_id=self.group.id, add_member_ids=["user_b"])
            self.assertEqual((answer["changed"], self.members()), (changed, ["user_a", "user_b"]))

    def test_update_refuses_mistakes(self):
        self._group("AEs", self.ann, ["user_a"])
        for args, text in (
            ({}, "Say what to change"),
            ({"remove_member_ids": ["user_a", "user_b"]}, "empty"),
            ({"add_member_ids": ["user_gone"]}, "not an active Close user"),
            ({"add_member_ids": ["user_a"], "remove_member_ids": ["user_a"]}, "both"),
            ({"member_order": ["user_a"]}, "user_a, user_b"),
            ({"member_order": ["user_a", "user_b", "user_b"]}, "once"),
            ({"name": "aes"}, "already has that name"),
        ):
            self.assertRefused(self.write("update_group", group_id=self.group.id, **args), text)
        self.assertEqual((self.group.name, self.members()), ("SDRs", ["user_a", "user_b"]))

    def test_delete_only_when_no_list_uses_it(self):
        self.log("One", datetime.utcnow())
        self.write("pause_lead_list", lead_list_id=self.demos.id)
        self.assertRefused(self.write("delete_group", group_id=self.group.id), "Demos")
        self.write("delete_lead_list", lead_list_id=self.demos.id)
        self.assertTrue(self.write("delete_group", group_id=self.group.id)["changed"])
        self.assertEqual(Rotation.query.filter_by(name="SDRs").count(), 0)
        entries = self.write("search_activity")["entries"]
        self.assertEqual([(e["lead"]["name"], e["lead_list"]["deleted"], e["group"]) for e in entries],
                         [("One", True, None)])


class LeadListToolsTest(WriteTestCase):
    def create(self, **changes):
        return self.write("create_lead_list", **{
            "name": "Inbound", "start_now": True, "filters": INBOUND, "assign_lead": self.assign, **changes})

    def test_create_and_start(self):
        made = self.create(trigger_workflow={"workflow_id": "seq_1", "runs_as": "assigned_person"})
        self.assertIn("created from now on", made["what_happened"])
        self.assertEqual(made["filter_check"]["matches_now"], 4)
        ll = db.session.get(LeadList, made["lead_list"]["id"])
        self.assertEqual((ll.status, ll.close_org_id, ll.rotation_id, ll.custom_field_label, ll.workflow_name),
                         ("active", "orga_one", self.group.id, "Owner", "Welcome"))
        self.assertFalse(ll.overwrite_existing)
        self.assertIsNone(ll.workflow_run_as_user_id)
        self.assertEqual(ll.seeded_lead_ids, ["lead_new"])
        self.assertIn("cf_source", json.dumps(ll.filters_json))

        again = self.create(name="INBOUND", start_now=False)
        self.assertEqual((again["changed"], again["lead_list"]["id"], ll.status), (False, ll.id, "active"))
        self.assertEqual(LeadList.query.count(), 4)

    def test_create_paused(self):
        made = self.create(start_now=False, assign_lead=None,
                           trigger_workflow={"workflow_id": "seq_1", "runs_as": "user_b"})
        ll = db.session.get(LeadList, made["lead_list"]["id"])
        self.assertEqual((ll.status, ll.last_checked_at, ll.workflow_run_as_user_name), ("paused", None, "Bo B"))
        self.write("resume_lead_list", lead_list_id=ll.id)
        self.assertEqual((ll.status, ll.seeded_lead_ids), ("active", ["lead_new"]))

    def test_mistakes_save_nothing(self):
        workflow = {"workflow_id": "seq_1", "runs_as": "user_b"}
        for args, text in (
            ({"filters": []}, "every lead"),
            ({"filters": None}, "filters or a Smart View"),
            ({"filters": [{"filter_type": "mystery", "field": "name"}]}, "mystery"),
            ({"assign_lead": None}, "assign_lead, trigger_workflow or both"),
            ({"assign_lead": {**self.assign, "field_id": "cf_nope"}}, "assignment_fields"),
            ({"assign_lead": {**self.assign, "overwrite": True}}, "overwrite"),
            ({"trigger_workflow": {**workflow, "workflow_id": "seq_nope"}}, "kind workflows"),
            ({"trigger_workflow": {**workflow, "runs_as": "user_gone"}}, "not an active Close user"),
            ({"assign_lead": None, "trigger_workflow": {**workflow, "runs_as": "assigned_person"}}, "runs_as"),
        ):
            self.assertRefused(self.create(**args), text)
        with mock.patch.object(FakeClose, "find_leads", side_effect=CloseAPIError("x", 503)):
            self.assertRefused(self.create(), "Try again")
        self.assertEqual(LeadList.query.count(), 3)
        self.assertTrue(self.create(filters=[], allow_every_lead=True)["changed"])

    def test_a_filter_part_with_no_effect_is_pointed_out(self):
        def find(_self, query, limit=0):
            return (4 if len(query["queries"]) == 3 else 50), []
        two = INBOUND + [{"filter_type": "exists", "field": "name", "is_set": True}]
        with mock.patch.object(FakeClose, "find_leads", find):
            self.assertIn("Warning", self.create(filters=two)["what_happened"])

    def test_a_setting_close_no_longer_has_is_explained(self):
        self.assertRefused(self.write("update_lead_list", lead_list_id=self.nurture.id, name="Later",
                                      trigger_workflow={"workflow_id": "seq_gone"}), "stop_workflow")

    def test_update_changes_only_what_is_sent(self):
        self.demos.last_checked_at = WEEKS_AGO
        answer = self.write("update_lead_list", lead_list_id=self.demos.id, name="Demo requests",
                            assign_lead={"replaces_existing_assignee": True})
        self.assertIn("next check", answer["what_happened"])
        self.assertEqual((self.demos.name, self.demos.overwrite_existing, self.demos.custom_field_id,
                          self.demos.rotation_id, self.demos.filters_json, self.demos.last_checked_at),
                         ("Demo requests", True, "cf_owner", self.group.id, {"type": "match_all"}, WEEKS_AGO))
        again = self.write("update_lead_list", lead_list_id=self.demos.id, name="Demo requests")
        self.assertFalse(again["changed"])

    def test_a_new_filter_starts_from_now(self):
        self.demos.last_checked_at = WEEKS_AGO
        answer = self.write("update_lead_list", lead_list_id=self.demos.id, filters=INBOUND)
        self.assertIn("started again", answer["what_happened"])
        self.assertGreater(self.demos.last_checked_at, datetime.utcnow() - timedelta(minutes=1))
        self.demos.last_checked_at = WEEKS_AGO
        self.assertFalse(self.write("update_lead_list", lead_list_id=self.demos.id, filters=INBOUND)["changed"])
        self.assertEqual(self.demos.last_checked_at, WEEKS_AGO)

    def test_turning_actions_on_and_off(self):
        lead_list = {"lead_list_id": self.demos.id}
        self.assertRefused(self.write("update_lead_list", **lead_list, stop_assigning=True), "or both")
        self.assertRefused(self.write("update_lead_list", **lead_list, trigger_workflow={"workflow_id": "seq_1"}),
                           "runs_as")
        self.write("update_lead_list", **lead_list,
                   trigger_workflow={"workflow_id": "seq_1", "runs_as": "assigned_person"})
        self.assertRefused(self.write("update_lead_list", **lead_list, stop_assigning=True), "runs_as")
        self.write("update_lead_list", **lead_list, stop_assigning=True, trigger_workflow={"runs_as": "user_b"})
        self.assertEqual((self.demos.assign_enabled, self.demos.rotation_id, self.demos.workflow_run_as_user_id),
                         (False, None, "user_b"))

    def test_update_refuses_mistakes(self):
        for args, text in (({}, "Say what to change"), ({"name": "nurture"}, "already has that name"),
                           ({"filters": []}, "every lead"), ({"filters": INBOUND, "smart_view_id": "save_a"}, "not both"),
                           ({"stop_assigning": True, "assign_lead": self.assign}, "both changed and turned off")):
            self.assertRefused(self.write("update_lead_list", lead_list_id=self.demos.id, **args), text)
        self.assertEqual((self.demos.name, self.demos.filters_json), ("Demos", {"type": "match_all"}))

    def test_a_change_made_meanwhile_is_not_overwritten(self):
        def edited_meanwhile(_self):
            LeadList.query.filter_by(id=self.demos.id).update({"overwrite_existing": True})
            db.session.commit()
            return [{"id": "cf_owner", "name": "Owner"}]
        db.session.commit()
        with mock.patch.object(FakeClose, "get_user_custom_fields", edited_meanwhile):
            self.assertRefused(self.write("update_lead_list", lead_list_id=self.demos.id, name="New"), "Someone else")
        self.assertEqual((self.demos.name, self.demos.overwrite_existing), ("Demos", True))

    def test_pause_and_resume(self):
        self.demos.last_checked_at = WEEKS_AGO
        for tool, changed, status in (("resume_lead_list", False, "active"), ("pause_lead_list", True, "paused"),
                                      ("pause_lead_list", False, "paused")):
            self.assertEqual(self.write(tool, lead_list_id=self.demos.id)["changed"], changed)
            self.assertEqual((self.demos.status, self.demos.last_checked_at), (status, WEEKS_AGO))
        answer = self.write("resume_lead_list", lead_list_id=self.demos.id)
        self.assertIn("from now on", answer["what_happened"])
        self.assertIn("between 2026-01-01T00:00:00Z and", answer["what_happened"])
        self.assertEqual(answer["lead_list"]["started_at"], answer["lead_list"]["up_to_date_as_of"])
        self.assertGreater(self.demos.last_checked_at, datetime.utcnow() - timedelta(minutes=1))

    def test_check_now_runs_in_the_background(self):
        with mock.patch.dict(_app.extensions, request_check=mock.Mock()) as extensions:
            self.assertTrue(self.write("check_lead_list_now", lead_list_id=self.demos.id)["changed"])
            self.assertRefused(self.write("check_lead_list_now", lead_list_id=self.nurture.id), "active")
            extensions["request_check"].assert_called_once_with(self.demos.id)

    def test_delete_stops_and_hides_it_but_keeps_its_history(self):
        self.log("One", datetime.utcnow())
        for changed in (True, False):
            self.assertEqual(self.write("delete_lead_list", lead_list_id=self.demos.id)["changed"], changed)
        self.assertEqual(engine.poll_queue(self.demos.id)["reason"], "not_active")
        self.assertRefused(self.write("get_lead_list", lead_list_id=self.demos.id), "There is no")
        self.assertRefused(self.write("resume_lead_list", lead_list_id=self.demos.id), "There is no")
        self.assertEqual([ll["name"] for ll in self.write("list_lead_lists")["lead_lists"]], ["Nurture"])
        self.assertEqual(self.write("list_groups")["groups"][0]["lead_lists"], 0)
        self.assertEqual(self.write("get_robin_status")["lead_lists"]["total"], 1)
        self.assertEqual(len(self.write("search_activity", lead_list_id=self.demos.id)["entries"]), 1)
        self.assertEqual(self.write("summarize_activity", group_by="day")["total"]["leads_assigned"], 1)
        # Its name is free again.
        self.assertTrue(self.create(name="Demos")["changed"])


class AtOnceTest(WriteTestCase):
    def at_once(self, *calls):
        db.session.commit()

        async def go():
            async with self.endpoint.running():
                return await asyncio.gather(*(self.send(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
                    self.writer) for tool, args in calls))
        answers = [json.loads(text)["result"]["structuredContent"] for _, _, text in self.run_async(go())]
        self.endpoint = McpEndpoint(_app)
        db.session.expire_all()
        return answers

    @unittest.skipUnless(_app.config["SQLALCHEMY_DATABASE_URI"].startswith("postgresql"),
                         "SQLite has no row locks")
    def test_two_changes_at_once(self):
        group = ("create_group", {"name": "AEs", "member_ids": ["user_a"]})
        answers = self.at_once(group, group)
        self.assertEqual(sorted(a["changed"] for a in answers), [False, True])
        self.assertEqual(Rotation.query.filter_by(name="AEs").count(), 1)
        lead_list = ("create_lead_list", {"name": "Inbound", "start_now": True, "filters": INBOUND,
                                          "assign_lead": self.assign})
        self.at_once(lead_list, lead_list)
        self.assertEqual(LeadList.query.filter_by(name="Inbound").count(), 1)
        self.at_once(("update_group", {"group_id": self.group.id, "name": "Reps"}),
                     ("update_group", {"group_id": self.group.id, "remove_member_ids": ["user_a"]}))
        self.assertEqual((self.group.name, self.members()), ("Reps", ["user_b"]))


if __name__ == "__main__":
    unittest.main()
