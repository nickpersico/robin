"""
The production entry point (asgi.py) must serve the Flask site unchanged.

Run with:  python -m unittest discover -s tests
"""
import asyncio
import atexit
import os
import tempfile
import unittest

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

from asgi import app, flask_app  # noqa: E402


async def _request(method, path, body=b"", headers=()):
    """Send one request to the ASGI app and return (status, headers, body)."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await app({
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "query_string": b"", "root_path": "",
        "headers": [(b"host", b"localhost"), *headers],
        "client": ("127.0.0.1", 1234), "server": ("localhost", 8080),
    }, receive, send)
    start = sent[0]
    return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in sent[1:])


class AsgiEntryPointTest(unittest.TestCase):
    def test_pages_match_flask(self):
        for path in ("/help", "/no-such-page"):
            expected = flask_app.test_client().get(path)
            status, headers, body = asyncio.run(_request("GET", path))
            self.assertEqual((status, body), (expected.status_code, expected.data))
            self.assertEqual(headers[b"content-type"].decode(), expected.headers["Content-Type"])

    def test_signed_out_post_redirects_to_sign_in(self):
        status, headers, _ = asyncio.run(_request(
            "POST", "/groups/new", b"name=SDRs",
            [(b"content-type", b"application/x-www-form-urlencoded"), (b"content-length", b"9")],
        ))
        expected = flask_app.test_client().post("/groups/new", data={"name": "SDRs"})
        self.assertEqual((status, headers.get(b"location", b"").decode()),
                         (expected.status_code, expected.headers.get("Location", "")))


if __name__ == "__main__":
    unittest.main()
