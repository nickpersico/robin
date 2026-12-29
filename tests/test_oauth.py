"""
Tests for Robin's OAuth sign-in for MCP clients: registering, approving,
swapping codes and tokens, and disconnecting.

Run with:  python -m unittest discover -s tests
"""
import atexit
import base64
import hashlib
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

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
from app.models import (  # noqa: E402
    ErrorLog, OAuthClient, OAuthCode, OAuthGrant, OAuthToken, User,
)
from app.services import client_metadata, oauth  # noqa: E402
from app.services.client_metadata import ClientMetadataError  # noqa: E402


class Browser(FlaskClient):
    """A test client that never reuses another client's signed-in user."""

    def open(self, *args, **kwargs):
        g.pop("_login_user", None)
        return super().open(*args, **kwargs)


_app = create_app()
_app.test_client_class = Browser
_app.config.update(MCP_ENABLED=True, PUBLIC_URL="https://robin.test")

CALLBACK = "https://chat.example/callback"
CLIENT_URL = "https://chat.example/client.json"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
READ, WRITE = "robin.read", "robin.write"


class OAuthTestCase(unittest.TestCase):
    def setUp(self):
        ctx = _app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.session.remove)
        db.create_all()
        for model in (OAuthToken, OAuthCode, OAuthGrant, OAuthClient, ErrorLog, User):
            db.session.query(model).delete()
        self.member = self._user("user_a", "orga_one")
        self.teammate = self._user("user_b", "orga_one")
        self.admin = self._user("user_boss", "orga_one", role="admin")
        self.pending = self._user("user_p", "orga_one", status="pending")
        self.other_admin = self._user("user_x", "orga_two", role="admin")
        db.session.commit()
        self.api = _app.test_client()

    def _user(self, close_id, org, role="member", **kwargs):
        user = User(close_user_id=close_id, close_org_id=org, email=f"{close_id}@example.com",
                    first_name=close_id, access_token=f"token-{close_id}", role=role, **kwargs)
        db.session.add(user)
        return user

    def sign_in(self, user):
        browser = _app.test_client()
        with browser.session_transaction() as session:
            session["_user_id"] = user.id
            session["_fresh"] = True
        return browser

    def register(self, **overrides):
        body = {"client_name": "Chat", "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"}
        body.update(overrides)
        return self.api.post("/oauth/register", json=body)

    def client_id(self, **overrides):
        return self.register(**overrides).json["client_id"]

    def url(self, client_id, /, **overrides):
        params = {
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "st&te",
            "scope": f"{READ} {WRITE}", "resource": "https://robin.test/mcp",
        }
        params.update(overrides)
        return "/oauth/authorize?" + urlencode({k: v for k, v in params.items() if v is not None})

    def submit(self, browser, url, user, scope=READ, **fields):
        page = browser.get(url)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))
        form = {"csrf_token": token.group(1) if token else "", "user_id": user.id, "scope": scope}
        form.update(fields)
        return browser.post(url, data=form)

    def approve(self, client_id, user=None, scope=READ, **params):
        """Approve in the browser and return the answer sent to the client."""
        user = user or self.member
        response = self.submit(self.sign_in(user), self.url(client_id, **params), user, scope)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return self.answer(response)

    def answer(self, response):
        return {k: v[0] for k, v in parse_qs(urlsplit(response.location).query).items()}

    def swap(self, client_id, code, **overrides):
        form = {"grant_type": "authorization_code", "client_id": client_id, "code": code,
                "code_verifier": VERIFIER, "redirect_uri": CALLBACK, "resource": "https://robin.test/mcp"}
        form.update(overrides)
        return self.api.post("/oauth/token", data={k: v for k, v in form.items() if v is not None})

    def refresh(self, client_id, token, **extra):
        return self.api.post("/oauth/token", data={
            "grant_type": "refresh_token", "client_id": client_id, "refresh_token": token, **extra})

    def connect(self, user=None, scope=READ, client_id=None):
        client_id = client_id or self.client_id()
        return client_id, self.swap(client_id, self.approve(client_id, user, scope)["code"]).json

    def grant(self, tokens):
        db.session.expire_all()
        return oauth.grant_for_access_token(tokens["access_token"])

    def later(self, **delta):
        """Move the clock forward for the OAuth rules."""
        now = datetime.utcnow() + timedelta(**delta)
        clock = mock.Mock(wraps=datetime)
        clock.utcnow.return_value = now
        patches = [mock.patch("app.services.oauth.datetime", clock),
                   mock.patch("app.models.oauth.datetime", clock)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)


class DiscoveryTest(OAuthTestCase):
    def test_metadata(self):
        server = self.api.get("/.well-known/oauth-authorization-server").json
        self.assertEqual(server["issuer"], "https://robin.test")
        self.assertEqual(server["token_endpoint"], "https://robin.test/oauth/token")
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])
        self.assertIn("none", server["token_endpoint_auth_methods_supported"])
        self.assertTrue(server["client_id_metadata_document_supported"])
        self.assertTrue(server["authorization_response_iss_parameter_supported"])
        for path in ("", "/mcp"):
            resource = self.api.get("/.well-known/oauth-protected-resource" + path)
            self.assertEqual(resource.json["resource"], "https://robin.test/mcp")
            self.assertEqual(resource.json["authorization_servers"], ["https://robin.test"])
            self.assertEqual(resource.headers["Access-Control-Allow-Origin"], "*")

    def test_everything_is_off_without_the_switch(self):
        with mock.patch.dict(_app.config, MCP_ENABLED=False):
            for path in ("/.well-known/oauth-authorization-server",
                         "/.well-known/oauth-protected-resource", "/oauth/authorize"):
                self.assertEqual(self.api.get(path).status_code, 404)
            for path in ("/oauth/register", "/oauth/token", "/oauth/revoke"):
                self.assertEqual(self.api.post(path).status_code, 404)
            self.assertNotIn("Connected apps", self.sign_in(self.member).get("/activity").get_data(as_text=True))


class RegistrationTest(OAuthTestCase):
    def test_public_client(self):
        response = self.register()
        self.assertEqual(response.status_code, 201)
        self.assertNotIn("client_secret", response.json)
        self.assertLess(abs(response.json["client_id_issued_at"] - time.time()), 5)

    def test_secret_is_stored_only_as_a_hash(self):
        secret = self.register(token_endpoint_auth_method=None).json["client_secret"]
        self.assertNotIn(secret, str(OAuthClient.query.one().__dict__))

    def test_return_addresses(self):
        for uri in ("http://chat.example/cb", "https://chat.example/cb#x", "https://me@chat.example/cb",
                    "javascript:alert(1)", "app://cb", "https://", "https://a.example\\@b.example/",
                    "https://a.example/ x", "http://localhost.evil.example/", 5):
            self.assertEqual(self.register(redirect_uris=[uri]).json["error"], "invalid_redirect_uri", uri)
        for uri in ("http://localhost/cb", "http://127.0.0.1:99/cb", "http://[::1]/cb"):
            self.assertEqual(self.register(redirect_uris=[uri]).status_code, 201, uri)
        mixed = self.register(redirect_uris=["app://cb", CALLBACK])
        self.assertEqual(mixed.json["redirect_uris"], [CALLBACK])

    def test_bad_requests(self):
        self.assertEqual(self.api.post("/oauth/register", data="nope").status_code, 400)
        self.assertEqual(self.api.post("/oauth/register", json=[1]).status_code, 400)
        self.assertEqual(self.register(redirect_uris=[CALLBACK] * 21).status_code, 400)
        self.assertEqual(self.register(token_endpoint_auth_method="private_key_jwt").status_code, 400)
        self.assertEqual(self.register(grant_types=["client_credentials"]).status_code, 400)
        self.assertGreaterEqual(self.register(client_name="x" * 40000).status_code, 400)
        self.assertEqual(OAuthClient.query.count(), 0)

    def test_limit_per_source(self):
        with mock.patch.object(oauth, "REGISTRATIONS_PER_HOUR", 2):
            def attempt(ip):
                return self.api.post("/oauth/register", json={"redirect_uris": [CALLBACK]},
                                     headers={"Fly-Client-IP": ip}).status_code
            self.assertEqual([attempt("2001:db8::1"), attempt("2001:db8::2"), attempt("2001:db8::3")],
                             [201, 201, 429])
            self.assertEqual(attempt("203.0.113.9"), 201)

    def test_name_is_made_safe(self):
        self.assertEqual(oauth.clean_name("Cl\u202eaude\n\x00  <b>"), "Claude <b>")
        page = self.sign_in(self.member).get(self.url(self.client_id(client_name="<script>x")))
        self.assertNotIn("<script>x", page.get_data(as_text=True))


class ConsentTest(OAuthTestCase):
    def test_signed_out_person_signs_in_first_and_comes_back(self):
        with mock.patch.object(oauth, "fetch_client_document") as fetch:
            response = self.api.get(self.url(CLIENT_URL))
            fetch.assert_not_called()
        self.assertEqual(response.status_code, 302)
        back = parse_qs(urlsplit(response.location).query)["next"][0]
        self.assertTrue(back.startswith("/oauth/authorize?"))
        self.assertEqual(parse_qs(urlsplit(back).query)["state"], ["st&te"])

    def test_page(self):
        response = self.sign_in(self.member).get(self.url(self.client_id()))
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Unverified name", html)
        self.assertIn(CALLBACK, html)
        self.assertNotIn("checked", html)
        self.assertNotIn('id="sidebar"', html)
        self.assertNotIn("snitcher", html)
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])

    def test_approve_and_cancel(self):
        client_id = self.client_id()
        answer = self.approve(client_id)
        self.assertEqual((answer["state"], answer["iss"]), ("st&te", "https://robin.test"))
        self.assertIn("code", answer)

        response = self.submit(self.sign_in(self.member), self.url(client_id), self.member, decision="cancel")
        self.assertTrue(response.location.startswith(CALLBACK))
        answer = self.answer(response)
        self.assertEqual((answer["error"], answer["iss"]), ("access_denied", "https://robin.test"))

    def test_approval_needs_the_form_token_and_a_choice(self):
        url = self.url(self.client_id())
        browser = self.sign_in(self.member)
        self.assertEqual(self.submit(browser, url, self.member, csrf_token="wrong").status_code, 400)
        self.assertEqual(self.submit(browser, url, self.member, csrf_token="").status_code, 400)
        self.assertEqual(self.submit(browser, url, self.member, scope="").status_code, 400)
        self.assertEqual(self.submit(browser, url, self.member, scope="robin.admin").status_code, 400)
        # The page was opened as someone else, for example another organization.
        self.assertEqual(self.submit(browser, url, self.teammate).status_code, 400)
        self.assertEqual(OAuthCode.query.count(), 0)

    def test_pending_person_can_only_grant_read(self):
        client_id = self.client_id()
        response = self.submit(self.sign_in(self.pending), self.url(client_id), self.pending, scope=WRITE)
        self.assertEqual(response.status_code, 400)
        self.assertIn("code", self.approve(client_id, self.pending, READ))

    def test_never_offers_more_than_the_app_asked_for(self):
        client_id = self.client_id()
        response = self.submit(self.sign_in(self.member), self.url(client_id, scope=READ), self.member, WRITE)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(oauth.offered_scopes(None), [READ, WRITE])
        self.assertEqual(oauth.offered_scopes("offline_access"), [READ, WRITE])

    def test_bad_requests_never_redirect(self):
        client_id = self.client_id()
        browser = self.sign_in(self.member)
        for params in ({"redirect_uri": "https://evil.example/"}, {"redirect_uri": CALLBACK + "/x"},
                       {"redirect_uri": None}, {"client_id": "nope"}, {"client_id": None},
                       {"response_type": "token"}, {"code_challenge": None},
                       {"code_challenge_method": "plain"}, {"resource": "https://other.example/mcp"},
                       {"state": "x" * 3000}):
            response = browser.get(self.url(client_id, **params))
            self.assertEqual(response.status_code, 400, params)
            self.assertNotIn("evil.example", response.get_data(as_text=True))
        self.assertEqual(browser.get(self.url(client_id) + "&scope=x").status_code, 400)

    def test_local_apps_may_use_any_port(self):
        client_id = self.client_id(redirect_uris=["http://localhost/callback"])
        browser = self.sign_in(self.member)

        def status(uri):
            return browser.get(self.url(client_id, redirect_uri=uri)).status_code

        self.assertEqual(status("http://localhost:3118/callback"), 200)
        self.assertEqual(status("http://localhost:3118/other"), 400)
        self.assertEqual(status("http://127.0.0.1:3118/callback"), 400)
        self.assertEqual(status("https://localhost:3118/callback"), 400)


class TokenTest(OAuthTestCase):
    def test_connect_and_use(self):
        _, tokens = self.connect(scope=WRITE)
        self.assertEqual((tokens["token_type"], tokens["expires_in"]), ("Bearer", 3600))
        self.assertEqual(tokens["scope"], f"{READ} {WRITE}")
        grant = self.grant(tokens)
        self.assertEqual(grant.user_id, self.member.id)
        self.assertTrue(grant.can_write)
        self.assertIsNone(oauth.grant_for_access_token(tokens["refresh_token"]))
        stored = str([row.token_hash for row in OAuthToken.query])
        self.assertNotIn(tokens["access_token"], stored)

    def test_scope_is_a_ceiling_and_role_still_applies(self):
        self.assertFalse(self.grant(self.connect(scope=READ)[1]).can_write)
        _, tokens = self.connect(scope=WRITE)
        self.member.status = "pending"
        db.session.commit()
        self.assertFalse(self.grant(tokens).can_write)

    def test_suspended_person_is_blocked_at_once(self):
        client_id, tokens = self.connect()
        self.member.status = "suspended"
        db.session.commit()
        self.assertIsNone(self.grant(tokens))
        self.assertEqual(self.refresh(client_id, tokens["refresh_token"]).json["error"], "invalid_grant")

    def test_code_checks(self):
        client_id, other = self.client_id(), self.client_id()
        code = self.approve(client_id)["code"]
        self.assertEqual(self.swap(other, code).json["error"], "invalid_grant")
        self.assertEqual(self.swap(client_id, code, code_verifier="w" * 50).json["error"], "invalid_grant")
        self.assertEqual(self.swap(client_id, code, code_verifier=None).json["error"], "invalid_grant")
        self.assertEqual(self.swap(client_id, code, redirect_uri="https://x.example").json["error"], "invalid_grant")
        self.assertEqual(self.swap(client_id, code, resource="https://x.example").json["error"], "invalid_target")
        self.assertEqual(self.swap("nope", code).status_code, 401)
        self.assertEqual(self.swap(client_id, code).status_code, 200)

    def test_expired_code(self):
        client_id = self.client_id()
        code = self.approve(client_id)["code"]
        self.later(minutes=6)
        self.assertEqual(self.swap(client_id, code).json["error"], "invalid_grant")

    def test_using_a_code_twice_ends_the_connection(self):
        client_id = self.client_id()
        code = self.approve(client_id)["code"]
        tokens = self.swap(client_id, code).json
        self.assertEqual(self.swap(client_id, code).json["error"], "invalid_grant")
        self.assertIsNone(self.grant(tokens))

    def test_clients_with_a_secret(self):
        for method in ("client_secret_basic", "client_secret_post"):
            client = self.register(token_endpoint_auth_method=method).json
            client_id, secret = client["client_id"], client["client_secret"]
            code = self.approve(client_id)["code"]
            self.assertEqual(self.swap(client_id, code).status_code, 401)
            self.assertEqual(self.swap(client_id, code, client_secret="wrong").status_code, 401)
            if method == "client_secret_post":
                response = self.swap(client_id, code, client_secret=secret)
            else:
                response = self.api.post("/oauth/token", auth=(client_id, secret), data={
                    "grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER})
            self.assertEqual(response.status_code, 200)

    def test_access_token_expires_and_refreshes(self):
        client_id, tokens = self.connect(scope=WRITE)
        self.later(minutes=61)
        self.assertIsNone(self.grant(tokens))
        renewed = self.refresh(client_id, tokens["refresh_token"]).json
        self.assertEqual(renewed["scope"], f"{READ} {WRITE}")
        self.assertIsNotNone(self.grant(renewed))

    def test_refresh_token_belongs_to_its_client(self):
        _, tokens = self.connect()
        self.assertEqual(self.refresh(self.client_id(), tokens["refresh_token"]).json["error"], "invalid_grant")
        self.assertIsNotNone(self.grant(tokens))

    def test_retry_is_fine_but_a_later_replay_ends_the_connection(self):
        client_id, tokens = self.connect()
        renewed = self.refresh(client_id, tokens["refresh_token"]).json
        self.assertEqual(self.refresh(client_id, tokens["refresh_token"]).status_code, 200)
        self.later(minutes=2)
        self.assertEqual(self.refresh(client_id, tokens["refresh_token"]).json["error"], "invalid_grant")
        self.assertIsNone(self.grant(renewed))
        self.assertEqual(self.refresh(client_id, renewed["refresh_token"]).json["error"], "invalid_grant")

    def test_unused_connection_expires(self):
        client_id, tokens = self.connect()
        self.later(days=61)
        self.assertEqual(self.refresh(client_id, tokens["refresh_token"]).json["error"], "invalid_grant")
        self.assertEqual(oauth.visible_grants(self.member).count(), 0)

    def test_revoke(self):
        client_id, tokens = self.connect()
        other = self.client_id()
        self.api.post("/oauth/revoke", data={"client_id": other, "token": tokens["refresh_token"]})
        self.assertIsNotNone(self.grant(tokens))
        response = self.api.post("/oauth/revoke", data={"client_id": client_id, "token": tokens["refresh_token"]})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.grant(tokens))
        self.assertEqual(self.api.post("/oauth/revoke", data={"client_id": client_id, "token": "x"}).status_code, 200)

    def test_cleanup(self):
        used, _ = self.connect()
        unused = self.client_id()
        self.later(days=8)
        oauth.purge_expired()
        self.assertEqual([c.client_id for c in OAuthClient.query], [used])
        self.assertEqual(OAuthCode.query.count(), 0)
        self.assertEqual([t.kind for t in OAuthToken.query], ["refresh"])
        self.assertNotEqual(used, unused)


class ConnectedAppsTest(OAuthTestCase):
    def disconnect(self, user, grant_id, **fields):
        browser = self.sign_in(user)
        with browser.session_transaction() as session:
            session["csrf_token"] = "known"
        return browser.post(f"/connected-apps/{grant_id}/disconnect", data={"csrf_token": "known", **fields})

    def test_who_sees_what(self):
        self.connect(self.member, client_id=self.client_id(client_name="Members app"))
        for user, sees in ((self.member, True), (self.admin, True),
                           (self.teammate, False), (self.other_admin, False)):
            html = self.sign_in(user).get("/connected-apps").get_data(as_text=True)
            self.assertEqual("Members app" in html, sees, user.close_user_id)

    def test_who_can_disconnect(self):
        _, tokens = self.connect()
        grant_id = self.grant(tokens).id
        self.assertEqual(self.disconnect(self.teammate, grant_id).status_code, 404)
        self.assertEqual(self.disconnect(self.other_admin, grant_id).status_code, 404)
        self.assertEqual(self.disconnect(self.member, grant_id, csrf_token="x").status_code, 400)
        self.assertIsNotNone(self.grant(tokens))
        self.assertEqual(self.disconnect(self.admin, grant_id).status_code, 302)
        self.assertIsNone(self.grant(tokens))


class UrlClientTest(OAuthTestCase):
    """Clients identified by a web address (CIMD)."""

    document = {"client_id": CLIENT_URL, "client_name": "Chat", "redirect_uris": [CALLBACK]}

    def serve(self, document=None, seconds=3600):
        patch = mock.patch.object(oauth, "fetch_client_document",
                                  return_value=(document or self.document, seconds))
        self.addCleanup(patch.stop)
        return patch.start()

    def test_connects_and_is_cached(self):
        fetch = self.serve()
        self.assertIn("chat.example", self.sign_in(self.member).get(self.url(CLIENT_URL)).get_data(as_text=True))
        _, tokens = self.connect(client_id=CLIENT_URL)
        self.assertIsNotNone(self.grant(tokens))
        self.assertEqual(fetch.call_count, 1)
        self.later(hours=2)
        self.sign_in(self.member).get(self.url(CLIENT_URL))
        self.assertEqual((fetch.call_count, OAuthClient.query.count()), (2, 1))

    def test_unusable_documents(self):
        for change in ({"client_name": None}, {"redirect_uris": []}, {"client_secret": "x"},
                       {"token_endpoint_auth_method": "client_secret_post"},
                       {"redirect_uris": ["https://elsewhere.example/"]}):
            self.serve({**self.document, **change}, 0)
            self.assertEqual(self.sign_in(self.member).get(self.url(CLIENT_URL)).status_code, 400, change)

    def test_refuses_unsafe_addresses(self):
        for url in ("http://chat.example/c", "https://chat.example", "https://chat.example/",
                    "https://chat.example:8443/c", "https://u:p@chat.example/c", "https://chat.example/c#x",
                    "https://chat.example/a/../c", "https://chat.example/%2e%2E/c",
                    "https://chat.example\\@x/c", "https://chat.example/c d", "https://x/" + "a" * 600):
            with self.assertRaises(ClientMetadataError, msg=url):
                client_metadata._split(url)

    def test_refuses_private_networks(self):
        for address in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0",
                        "100.64.0.1", "224.0.0.1", "::1", "::", "fe80::1", "fdaa::3", "::ffff:10.0.0.1",
                        "64:ff9b::a00:1", "2002:a00:1::", "2001:0:a00:1::", "fe80::1%eth0", "ff02::1"):
            self.assertFalse(client_metadata.is_public(address), address)
        for address in ("8.8.8.8", "2606:4700::1111"):
            self.assertTrue(client_metadata.is_public(address), address)

        # One private answer among public ones is enough to refuse.
        answers = [(0, 0, 0, "", (a, 443)) for a in ("8.8.8.8", "10.0.0.1")]
        with mock.patch.object(socket, "getaddrinfo", return_value=answers), \
                mock.patch.object(socket, "create_connection") as connect:
            with self.assertRaises(ClientMetadataError):
                client_metadata.fetch_client_document(CLIENT_URL)
            connect.assert_not_called()

    def get(self, *chunks, pause=0):
        """Fetch from a local server that sends ``chunks``, with TLS left out."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def answer():
            conn, _ = server.accept()
            with conn:
                conn.recv(4096)
                try:
                    for chunk in chunks:
                        conn.sendall(chunk)
                        time.sleep(pause)
                except OSError:
                    pass

        threading.Thread(target=answer, daemon=True).start()
        plain = socket.create_connection(server.getsockname())
        context = mock.Mock()
        context.wrap_socket.return_value = _PlainTLS(plain)
        with mock.patch.object(client_metadata.ssl, "create_default_context", return_value=context), \
                mock.patch.object(socket, "create_connection"):
            return client_metadata._get("chat.example", "8.8.8.8", "/client.json")

    def test_fetch_limits(self):
        head = b"HTTP/1.1 200 OK\r\nCache-Control: max-age=60\r\n\r\n"
        self.assertEqual(self.get(head + b"{}"), (b"{}", "max-age=60"))
        with self.assertRaises(ClientMetadataError):
            self.get(b"HTTP/1.1 302 Found\r\nLocation: http://10.0.0.1/\r\n\r\n")
        with self.assertRaises(ClientMetadataError):
            self.get(head + b"x" * (client_metadata.MAX_BYTES + 1))

    def test_slow_server_is_cut_off(self):
        started = time.monotonic()
        with mock.patch.object(client_metadata, "TIMEOUT_SECONDS", 0.5):
            try:
                self.get(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n", *[b"x"] * 100, pause=0.1)
            except ClientMetadataError:
                pass
        self.assertLess(time.monotonic() - started, 2)

    def test_document_must_match_its_address(self):
        with mock.patch.object(client_metadata, "_public_address", return_value="8.8.8.8"):
            for body in (b'{"client_id": "https://other.example/c"}', b"[]", b"<html>"):
                with mock.patch.object(client_metadata, "_get", return_value=(body, "")):
                    with self.assertRaises(ClientMetadataError):
                        client_metadata.fetch_client_document(CLIENT_URL)

    def test_cache_time_has_limits(self):
        self.assertEqual(client_metadata._cache_seconds("max-age=1"), 300)
        self.assertEqual(client_metadata._cache_seconds("max-age=99999999"), 86400)
        self.assertEqual(client_metadata._cache_seconds("no-store"), 300)
        self.assertEqual(client_metadata._cache_seconds(""), 3600)


class _PlainTLS:
    """A plain socket with the one extra method the fetch calls on a TLS one."""

    def __init__(self, sock):
        self._sock = sock

    def do_handshake(self):
        pass

    def __getattr__(self, name):
        return getattr(self._sock, name)


if __name__ == "__main__":
    unittest.main()
