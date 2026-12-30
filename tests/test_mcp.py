"""
Tests for Robin's MCP server: who may call it, what the read tools return, and
that nothing crosses between organizations.

Run with:  python -m unittest discover -s tests
"""
import asyncio
import atexit
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret")

_DB_FD, _DB_PATH = tempfile.mkstemp(suffix=".sqlite")
# Set TEST_DATABASE_URL to a throwaway Postgres to test the row locks too:
#   TEST_DATABASE_URL=postgresql://... python -m unittest discover -s tests -p "test_mcp*.py"
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_DB_PATH}"


def _remove_db_file():
    os.close(_DB_FD)
    try:
        os.remove(_DB_PATH)
    except OSError:
        pass


# In a combined run every module shares the first temp DB, so only clean up at exit.
atexit.register(_remove_db_file)

import asgi  # noqa: E402
from app.extensions import db  # noqa: E402
from app.mcp import runner  # noqa: E402
from app.mcp.endpoint import McpEndpoint  # noqa: E402
from app.models import (  # noqa: E402
    AssignmentLog, ErrorLog, LeadList, McpToolCall, OAuthClient, OAuthCode, OAuthGrant,
    OAuthToken, Rotation, RotationMember, User,
)
from app.services import oauth  # noqa: E402
from app.services.close_api import CloseAPIError, CloseClient  # noqa: E402

_app = asgi.flask_app
READ_TOOLS = ["get_group", "get_lead_list", "get_robin_status", "list_close_options", "list_groups",
              "list_lead_lists", "preview_lead_filter", "search_activity", "summarize_activity"]


class FakeClose:
    def __init__(self, user=None, time_limit=None):
        self.user = user

    def get_me(self):
        return {}

    def get_active_org_members(self):
        return [{"id": "user_a", "email": "ann@example.com", "first_name": "Ann", "last_name": "A"},
                {"id": "user_b", "email": "bo@example.com", "first_name": "Bo", "last_name": "B"}]

    def get_user_custom_fields(self):
        return [{"id": "cf_owner", "name": "Owner"}]

    def get_lead_smart_views(self):
        return [{"id": "save_a", "name": "Hot", "depends_on_viewer": False}]

    def find_leads(self, query, limit=0):
        total = 50 if len(query["queries"]) == 1 else 4
        return total, [{"id": "lead_a", "display_name": "Acme", "date_created": "2026-01-01"}][:limit]

    def get_names(self, path):
        return {"cf_owner": "Owner"} if path == "/custom_field/lead/" else {}

    def get_workflows(self):
        raise CloseAPIError("GET /sequence/ failed: HTTP 429 - secret detail", status_code=429)


class McpTestCase(unittest.TestCase):
    def setUp(self):
        ctx = _app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.session.remove)
        db.create_all()
        for model in (McpToolCall, OAuthToken, OAuthCode, OAuthGrant, OAuthClient, AssignmentLog,
                      LeadList, RotationMember, Rotation, ErrorLog, User):
            db.session.query(model).delete()
        runner._recent_calls.clear()

        self.ann = self._user("user_a", "orga_one")
        self.eve = self._user("user_x", "orga_two")
        db.session.flush()
        self.client = OAuthClient(client_id="c", registration="dcr", name="Chat", redirect_uris=[])
        db.session.add(self.client)
        db.session.flush()
        self.ann_token, self.eve_token = self.connect(self.ann), self.connect(self.eve)

        self.group = self._group("SDRs", self.ann, ["user_a", "user_b"])
        self.demos = self._list("Demos", self.group)
        self.nurture = self._list("Nurture", None, status="paused", assign_enabled=False,
                                  workflow_enabled=True, workflow_id="seq_1", workflow_name="Welcome",
                                  workflow_run_as_user_id="user_b", workflow_run_as_user_name="Bo B")
        self.foreign_group = self._group("Secret group", self.eve, ["user_x"])
        self.foreign_list = self._list("Secret list", self.foreign_group)
        db.session.commit()

        patcher = mock.patch("app.mcp.runner.CloseClient", FakeClose)
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.dict(_app.config, MCP_ENABLED=True, PUBLIC_URL="https://robin.test"):
            self.endpoint = McpEndpoint(_app)
        patcher = mock.patch.dict(_app.config, MCP_ENABLED=True, PUBLIC_URL="https://robin.test")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _user(self, close_id, org, **kwargs):
        user = User(close_user_id=close_id, close_org_id=org, email=f"{close_id}@example.com",
                    first_name=close_id, access_token=f"close-{close_id}", role="member", **kwargs)
        db.session.add(user)
        return user

    def connect(self, user, scope="robin.read"):
        grant = OAuthGrant(client_pk=self.client.id, user_id=user.id, scope=scope,
                           expires_at=datetime.utcnow() + timedelta(days=60))
        db.session.add(grant)
        db.session.flush()
        return oauth._issue_tokens(grant)["access_token"]

    def _group(self, name, owner, member_ids):
        group = Rotation(name=name, owner_id=owner.id, close_org_id=owner.close_org_id)
        db.session.add(group)
        db.session.flush()
        for position, close_id in enumerate(member_ids):
            db.session.add(RotationMember(rotation_id=group.id, close_user_id=close_id,
                                          close_user_name=f"Name {close_id}", position=position))
        db.session.flush()
        return group

    def _list(self, name, group, **kwargs):
        settings = {"status": "active", "assign_enabled": True, "custom_field_id": "cf_owner",
                    "custom_field_label": "Owner", "filters_json": {"type": "match_all"},
                    "last_checked_at": datetime.utcnow(), **kwargs}
        row = LeadList(name=name, rotation_id=group.id if group else None,
                       close_org_id=group.close_org_id if group else "orga_one", **settings)
        db.session.add(row)
        db.session.flush()
        return row

    def log(self, lead, at, lead_list=None, person="user_a", **kwargs):
        lead_list = lead_list or self.demos
        member = next((m for m in lead_list.rotation.members if m.close_user_id == person), None) \
            if lead_list.rotation else None
        db.session.add(AssignmentLog(
            queue_id=lead_list.id, close_lead_id=f"lead_{lead}", close_lead_name=lead, assigned_at=at,
            close_user_id=person, close_user_name=f"Name {person}" if person else None,
            rotation_member_id=member.id if member else None, **kwargs))
        db.session.commit()

    async def send(self, body, token, headers=(), method="POST"):
        sent, payload = [], json.dumps(body).encode()

        async def receive():
            return {"type": "http.request", "body": payload, "more_body": False}

        async def send(message):
            sent.append(message)

        base = {"host": "robin.test", "content-type": "application/json",
                "accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"}
        if token:
            base["authorization"] = f"Bearer {token}"
        base.update(headers)
        await self.endpoint({
            "type": "http", "http_version": "1.1", "method": method, "scheme": "https", "path": "/mcp",
            "raw_path": b"/mcp", "query_string": b"", "root_path": "",
            "headers": [(k.encode(), v.encode()) for k, v in base.items()],
            "client": ("127.0.0.1", 1), "server": ("robin.test", 443),
        }, receive, send)
        text = b"".join(m.get("body", b"") for m in sent[1:])
        return sent[0]["status"], {k.decode(): v.decode() for k, v in sent[0]["headers"]}, text

    def request(self, *args, **kwargs):
        db.session.commit()

        async def go():
            async with self.endpoint.running():
                return await self.send(*args, **kwargs)
        result = self.run_async(go())
        # The SDK's session manager can only be started once.
        self.endpoint = McpEndpoint(_app)
        db.session.expire_all()
        return result

    def run_async(self, coroutine):
        """Run on a new event loop, with limiters that belong to it."""
        with mock.patch.multiple(runner, _threads=runner.anyio.CapacityLimiter(2),
                                 _identity_threads=runner.anyio.CapacityLimiter(2)):
            return asyncio.run(coroutine)

    def rpc(self, method, params=None, token=None):
        status, _, text = self.request(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, token or self.ann_token)
        self.assertEqual(status, 200, text)
        return json.loads(text)["result"]

    def call(self, tool, token=None, **arguments):
        """The tool's data, or its error text if it refused."""
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments}, token)
        if result.get("isError"):
            return result["content"][0]["text"]
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]


class AccessTest(McpTestCase):
    ping = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

    def test_needs_a_valid_token(self):
        status, headers, _ = self.request(self.ping, None)
        self.assertEqual(status, 401)
        self.assertIn('resource_metadata="https://robin.test/.well-known/oauth-protected-resource/mcp"',
                      headers["www-authenticate"])
        self.assertIn('scope="robin.read robin.write"', headers["www-authenticate"])
        self.assertNotIn("error=", headers["www-authenticate"])
        for bad in ("nope", self.ann.access_token):
            status, headers, _ = self.request(self.ping, bad)
            self.assertEqual(status, 401)
            self.assertIn('error="invalid_token"', headers["www-authenticate"])

    def test_suspended_person_and_disconnected_app_are_stopped(self):
        self.ann.status = "suspended"
        self.assertEqual(self.request(self.ping, self.ann_token)[0], 401)
        self.ann.status = "active"
        self.assertEqual(self.request(self.ping, self.ann_token)[0], 200)
        oauth.revoke_grant(OAuthGrant.query.filter_by(user_id=self.ann.id).one())
        self.assertEqual(self.request(self.ping, self.ann_token)[0], 401)

    def test_pending_person_can_read(self):
        self.ann.status = "pending"
        self.assertEqual(len(self.call("list_groups")["groups"]), 1)

    def test_other_hosts_and_websites_are_refused(self):
        self.assertEqual(self.request(self.ping, self.ann_token, {"host": "evil.example"})[0], 421)
        self.assertEqual(self.request(self.ping, self.ann_token, {"origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.request(self.ping, self.ann_token, {"origin": "https://claude.ai"})[0], 200)

    def test_tools_are_all_read_only(self):
        tools = self.rpc("tools/list")["tools"]
        self.assertEqual(sorted(t["name"] for t in tools), READ_TOOLS)
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"], tool["name"])
            self.assertLessEqual(len(tool["name"]), 64)
            for name, argument in tool["inputSchema"]["properties"].items():
                self.assertIn("description", argument, f"{tool['name']}.{name}")

    def test_people_calling_at_once_see_only_their_own(self):
        db.session.commit()

        async def go():
            async with self.endpoint.running():
                body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "list_groups", "arguments": {}}}
                return await asyncio.gather(*(
                    self.send(body, token) for _ in range(10) for token in (self.ann_token, self.eve_token)))
        answers = [json.loads(text)["result"]["structuredContent"]["groups"] for _, _, text in self.run_async(go())]
        self.assertEqual([[g["name"] for g in a] for a in answers], [["SDRs"], ["Secret group"]] * 10)

    def test_off_switch(self):
        self.assertIs(asgi.build(mcp_enabled=False), asgi.site)
        self.assertEqual(_app.test_client().post("/mcp").status_code, 404)

    def test_rate_limit(self):
        with mock.patch.object(runner, "CALLS_PER_MINUTE", 2):
            self.call("list_groups")
            self.call("list_groups")
            self.assertIn("2 calls a minute", self.call("list_groups"))
            self.assertIn("groups", self.call("list_groups", self.eve_token))
        self.assertEqual(McpToolCall.query.count(), 3)  # refused calls aren't recorded

    def test_slow_calls_do_not_hold_up_other_people(self):
        db.session.commit()
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "list_close_options", "arguments": {"kind": "teammates"}}}
        started = {}

        async def timed(name, *args):
            result = await self.send(*args)
            started[name] = time.monotonic() - begun
            return json.loads(result[2])["result"]

        async def go():
            async with self.endpoint.running():
                busy = [asyncio.create_task(timed(f"slow{i}", call, self.ann_token)) for i in range(14)]
                await asyncio.sleep(0.05)
                await timed("eve", self.ping, self.eve_token)
                return await asyncio.gather(*busy)

        def slow(_self):
            time.sleep(0.2)
            return []
        begun = time.monotonic()
        with mock.patch.object(FakeClose, "get_active_org_members", slow):
            answers = self.run_async(go())
        self.assertLess(started["eve"], 0.2)
        busy = [a["content"][0]["text"] for a in answers if a.get("isError")]
        self.assertEqual(len(busy), 2)  # 2 at once and 10 in line
        self.assertIn("still working", busy[0])
        self.assertEqual(runner._slots, {})

    def test_advice_matches_the_problem_with_close(self):
        for error, sign_in in ((CloseAPIError("GET /me/ failed", 401), True),
                               (CloseAPIError("Token refresh failed: HTTP 400", 400), True),
                               (CloseAPIError("Access token expired and no refresh token available."), True),
                               (CloseAPIError("Token refresh failed: ConnectTimeout"), False),
                               (CloseAPIError("Token refresh failed: HTTP 503", 503), False),
                               (CloseAPIError("Database is read-only; skipping token refresh"), False),
                               (CloseAPIError("GET /x/ failed", 403), False)):
            self.assertEqual("sign in" in runner.close_problem(error), sign_in, str(error))

    def test_open_streams_are_off(self):
        status, _, text = self.request(
            {"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen", "params": {}}, self.ann_token,
            {"mcp-protocol-version": "2026-07-28"})
        self.assertIn("error", json.loads(text))

    def test_calls_are_recorded(self):
        self.call("get_group", group_id=self.group.id)
        self.call("get_group", group_id="ro_nope")
        with mock.patch("app.mcp.read_tools.groups.list_groups", side_effect=RuntimeError("secret detail")):
            message = self.call("list_groups")
        self.assertNotIn("secret detail", message)
        rows = McpToolCall.query.order_by(McpToolCall.called_at).all()
        self.assertEqual([(r.tool, r.record_id, r.outcome) for r in rows], [
            ("get_group", self.group.id, "ok"), ("get_group", "ro_nope", "refused"), ("list_groups", None, "failed")])
        self.assertEqual({r.close_org_id for r in rows}, {"orga_one"})


class ReadToolsTest(McpTestCase):
    def test_other_organizations_are_invisible(self):
        self.log("Theirs", datetime.utcnow(), self.foreign_list, "user_x")
        for tool, args in (("get_group", {"group_id": self.foreign_group.id}),
                           ("get_lead_list", {"lead_list_id": self.foreign_list.id}),
                           ("list_lead_lists", {"group_id": self.foreign_group.id}),
                           ("search_activity", {"group_id": self.foreign_group.id}),
                           ("search_activity", {"lead_list_id": self.foreign_list.id}),
                           ("summarize_activity", {"group_by": "day", "lead_list_id": self.foreign_list.id})):
            self.assertIn("There is no", self.call(tool, **args), tool)
        everything = json.dumps([self.call("list_groups"), self.call("list_lead_lists"),
                                 self.call("search_activity"), self.call("search_activity", person_id="user_x"),
                                 self.call("summarize_activity", group_by="person"), self.call("get_robin_status")])
        self.assertNotIn("Secret", everything)
        self.assertNotIn("Theirs", everything)
        self.assertNotIn("user_x", everything)

    def test_status(self):
        status = self.call("get_robin_status")
        self.assertEqual(status["access"], {"granted": "read only", "can_make_changes_now": False})
        self.assertEqual(status["close_connection"], "working")
        self.assertEqual(status["lead_lists"], {"total": 2, "active": 1})
        self.assertEqual(status["needs_attention"], [])
        self.demos.last_checked_at = datetime.utcnow() - timedelta(hours=1)
        for member in self.group.members:
            member.is_active = False
        with mock.patch.object(FakeClose, "get_me", side_effect=CloseAPIError("x", 401)):
            status = self.call("get_robin_status")
        self.assertIn("sign in to Robin again", status["close_connection"])
        with mock.patch.object(FakeClose, "get_me", side_effect=CloseAPIError("x", 503)):
            self.assertNotIn("sign in", self.call("get_robin_status")["close_connection"])
        self.assertEqual(len(status["needs_attention"][0]["problems"]), 2)

    def test_write_scope_reports_what_the_person_can_do(self):
        token = self.connect(self.ann, "robin.read robin.write")
        for on in (True, False):
            with mock.patch.dict(_app.config, MCP_WRITES_ENABLED=on):
                self.assertEqual(self.call("get_robin_status", token)["access"],
                                 {"granted": "read, write and delete", "can_make_changes_now": on})

    def test_groups(self):
        self.log("One", datetime(2026, 5, 1, 12))
        self.log("Two", datetime(2026, 5, 2, 12))
        listed = self.call("list_groups", search="sdr")["groups"]
        self.assertEqual([(g["name"], g["members"], g["lead_lists"], g["last_activity_at"]) for g in listed],
                         [("SDRs", 2, 1, "2026-05-02T12:00:00Z")])
        self.assertEqual(self.call("list_groups", search="zzz"), {"groups": []})
        self.group.current_index = 1
        group = self.call("get_group", group_id=self.group.id)
        self.assertEqual(group["next_up"]["close_user_id"], "user_b")
        self.assertEqual([(m["close_user_id"], m["leads_since_added"]) for m in group["members"]],
                         [("user_a", 2), ("user_b", 0)])
        self.assertEqual([ll["name"] for ll in group["lead_lists"]], ["Demos"])

    def test_lead_lists(self):
        def names(**args):
            return [ll["name"] for ll in self.call("list_lead_lists", **args)["lead_lists"]]
        self.assertEqual(names(), ["Demos", "Nurture"])
        self.assertEqual(names(status="paused"), ["Nurture"])
        self.assertEqual(names(group_id=self.group.id), ["Demos"])
        self.assertEqual(names(search="nur"), ["Nurture"])
        full = self.call("get_lead_list", lead_list_id=self.demos.id)
        self.assertEqual(full["filter"], {"type": "match_all"})
        self.assertEqual(full["actions"]["assign_lead"]["group"]["name"], "SDRs")
        self.assertNotIn("trigger_workflow", full["actions"])
        nurture = self.call("get_lead_list", lead_list_id=self.nurture.id)["actions"]
        self.assertEqual(nurture["trigger_workflow"]["runs_as"]["name"], "Bo B")

    def test_close_options(self):
        found = self.call("list_close_options", kind="teammates", search="bo@")
        self.assertEqual([o["id"] for o in found["options"]], ["user_b"])
        self.assertEqual(self.call("list_close_options", kind="assignment_fields")["options"][0]["name"], "Owner")
        message = self.call("list_close_options", kind="workflows")
        self.assertIn("limiting requests", message)
        self.assertNotIn("secret detail", message)
        self.assertIn("kind", self.call("list_close_options", kind="passwords"))

    def test_preview_lead_filter(self):
        found = self.call("preview_lead_filter", filters=[
            {"filter_type": "exists", "field": "cf_owner", "is_set": False}])
        self.assertEqual(found["filter_in_words"], "NOT (Owner is set)")
        self.assertEqual((found["matches_now"], found["all_leads"]), (4, 50))
        self.assertEqual(found["examples"][0]["url"], "https://app.close.com/lead/lead_a/")
        self.assertIn("every lead", self.call("preview_lead_filter", filters=[])["notes"][0])
        self.assertIn("who is looking", self.call("preview_lead_filter", filters=[
            {"filter_type": "reference", "field": "cf_owner", "references": ["CURRENT_USER"]}]))
        self.assertIn("either", self.call("preview_lead_filter"))
        self.assertEqual(self.call("list_close_options", kind="smart_views")["options"][0]["id"], "save_a")

    def test_search_activity(self):
        same = datetime(2026, 5, 1, 12)
        for name in ("A", "B", "C"):
            self.log(name, same)
        self.log("Later", datetime(2026, 5, 3), person="user_b", workflow_id="seq_1", workflow_name="Welcome")
        self.log("Flow", datetime(2026, 5, 4), self.nurture, person=None, workflow_id="seq_1")

        seen, cursor = [], None
        while True:
            page = self.call("search_activity", limit=2, **({"cursor": cursor} if cursor else {}))
            seen += [e["lead"]["name"] for e in page["entries"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen[:2], ["Flow", "Later"])
        self.assertEqual(sorted(seen), ["A", "B", "C", "Flow", "Later"])

        self.assertEqual(len(self.call("search_activity", person_id="user_b")["entries"]), 1)
        self.assertEqual(len(self.call("search_activity", lead="lead_A")["entries"]), 1)
        entry = self.call("search_activity", lead="Flow")["entries"][0]
        self.assertIsNone(entry["assigned_to"])
        self.assertIsNone(entry["group"])
        self.assertIn("cursor", self.call("search_activity", cursor="!!"))
        self.assertIn("not a name", self.call("search_activity", person_id="Bo"))
        self.assertEqual(self.call("search_activity", lead="%")["entries"], [])

    def test_days_follow_the_time_zone(self):
        self.log("Late", datetime(2026, 5, 2, 3))  # still May 1 in New York
        day = {"start_date": "2026-05-01", "end_date": "2026-05-01"}
        self.assertEqual(self.call("search_activity", **day)["entries"], [])
        self.assertEqual(len(self.call("search_activity", time_zone="America/New_York", **day)["entries"]), 1)
        summary = self.call("summarize_activity", group_by="day", time_zone="America/New_York",
                            start_date="2026-05-01", end_date="2026-05-02")
        self.assertEqual([d["leads_assigned"] for d in summary["by_day"]], [1, 0])

    def test_summaries(self):
        when = datetime(2026, 5, 1, 12)
        for name, person in (("A", "user_a"), ("B", "user_a"), ("C", "user_b")):
            self.log(name, when, person=person)
        self.log("D", when, self.nurture, person=None, workflow_id="seq_1")
        dates = {"start_date": "2026-05-01", "end_date": "2026-05-01"}
        people = self.call("summarize_activity", group_by="person", **dates)
        self.assertEqual([(p["id"], p["leads_assigned"]) for p in people["by_person"]], [("user_a", 2), ("user_b", 1)])
        self.assertEqual(people["total"], {"leads_assigned": 3, "workflows_triggered": 1})
        lists = self.call("summarize_activity", group_by="lead_list", **dates)["by_lead_list"]
        self.assertEqual([(ll["name"], ll["workflows_triggered"]) for ll in lists], [("Demos", 0), ("Nurture", 1)])
        by_group = self.call("summarize_activity", group_by="group", **dates)["by_group"]
        self.assertEqual([(g["name"], g["leads_assigned"], g["workflows_triggered"]) for g in by_group],
                         [("SDRs", 3, 0), (None, 0, 1)])
        self.assertEqual(self.call("summarize_activity", group_by="day")["total"]["leads_assigned"], 0)

    def test_long_results_say_so(self):
        with mock.patch("app.mcp.read_tools.MAX_LISTED", 1):
            found = self.call("list_lead_lists")
        self.assertEqual(len(found["lead_lists"]), 1)
        self.assertIn("1 of 2", found["note"])

    def test_the_first_days_of_the_calendar(self):
        self.assertIsInstance(self.call("summarize_activity", group_by="person", end_date="0001-01-03"), dict)

    def test_bad_dates(self):
        for args in ({"start_date": "2026-05-02", "end_date": "2026-05-01"},
                     {"start_date": "2020-01-01", "end_date": "2026-05-01"}, {"start_date": "yesterday"},
                     {"end_date": "9999-12-31"}, {"start_date": "0001-01-01", "end_date": "0001-01-02", "time_zone": "Asia/Tokyo"},
                     {"time_zone": "Mars/Base"}, {"time_zone": "../etc/passwd"}):
            self.assertIsInstance(self.call("summarize_activity", group_by="day", **args), str, args)


class CloseTimeLimitTest(unittest.TestCase):
    def test_gives_up_instead_of_waiting_out_a_long_rate_limit(self):
        busy = mock.Mock(status_code=429, ok=False, headers={"Retry-After": "20"}, text="")
        user = mock.Mock(token_expires_at=None, access_token="x")
        spent = CloseClient(user, time_limit=0)
        with _app.app_context(), self.assertRaisesRegex(CloseAPIError, "out of time"):
            spent.get_me()
        with _app.app_context(), mock.patch("app.services.close_api.requests.request", return_value=busy) as send:
            started = time.monotonic()
            with self.assertRaises(CloseAPIError):
                CloseClient(user, time_limit=15).get_me()
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(send.call_count, 1)
        self.assertLessEqual(send.call_args.kwargs["timeout"][1], 15)


if __name__ == "__main__":
    unittest.main()
