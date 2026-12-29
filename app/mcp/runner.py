"""
Runs MCP tools. Tools are ordinary functions that take the call's arguments and
return plain data; everything they share happens here.
"""
import contextvars
import functools
import inspect
import logging
import time
from collections import deque

import anyio
import anyio.to_thread
from flask import g
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from ..extensions import db
from ..models.mcp_tool_call import OUTCOME_FAILED, OUTCOME_OK, OUTCOME_REFUSED, McpToolCall
from ..models.oauth import OAuthGrant
from ..services.close_api import CloseAPIError, CloseClient
from ..services.errors import ValidationError

logger = logging.getLogger(__name__)

# How many MCP requests may use the database at once. The website has 4 threads
# and the lead check has 1; together they must leave some of SQLAlchemy's 15
# connections free, because a few steps need a second one.
MCP_THREADS = 4
_threads = anyio.CapacityLimiter(MCP_THREADS)

CALLS_PER_MINUTE = 60

# The longest a tool waits for one answer from Close, in seconds.
CLOSE_TIME_LIMIT = 15

# The connection behind the current request, set by the endpoint.
current_grant_id = contextvars.ContextVar("current_grant_id")

# When each connection made its recent calls. Robin runs as one process.
_recent_calls = {}


class ToolRefused(Exception):
    """The call can't be done as asked. The message tells the app what to do."""


async def in_app_thread(app, fn, *args):
    """Run blocking ``fn`` in a worker thread, inside Flask's app context."""
    def run():
        with app.app_context():
            return fn(*args)
    return await anyio.to_thread.run_sync(run, limiter=_threads)


def add_tool(server, app, fn, title, record=None):
    """
    Offer ``fn`` as a read-only tool. Its name, arguments and docstring are what
    the AI app sees. ``record`` names the argument that says what it's about.
    """
    @functools.wraps(fn)
    async def call(**arguments):
        return await in_app_thread(app, _run, fn, arguments, record, current_grant_id.get())

    server.add_tool(
        call, title=title, description=inspect.cleandoc(fn.__doc__), structured_output=True,
        annotations=ToolAnnotations(
            title=title, read_only_hint=True, destructive_hint=False,
            idempotent_hint=True, open_world_hint=False),
    )


def _run(fn, arguments, record, grant_id):
    started = time.monotonic()
    outcome = OUTCOME_FAILED
    # Read again rather than trusting the check at the door, so a suspended
    # person or disconnected app is stopped however the call got here.
    grant = db.session.get(OAuthGrant, grant_id)
    if grant is None or not grant.is_live or grant.user.is_suspended:
        raise ToolError("This connection to Robin has ended. Connect again.")
    g.mcp_grant, g.mcp_user = grant, grant.user
    org_id = grant.user.close_org_id
    try:
        _check_rate(grant_id)
        result = fn(**arguments)
        outcome = OUTCOME_OK
        return result
    except (ToolRefused, ValidationError) as e:
        outcome = OUTCOME_REFUSED
        raise ToolError(str(e)) from e
    except CloseAPIError as e:
        logger.warning("MCP tool %s: Close request failed: %s", fn.__name__, e)
        raise ToolError(close_problem(e)) from e
    finally:
        _record(grant_id, org_id, fn.__name__, arguments.get(record) if record else None,
                outcome, started)


def _check_rate(grant_id):
    now = time.monotonic()
    calls = _recent_calls.setdefault(grant_id, deque())
    while calls and now - calls[0] > 60:
        calls.popleft()
    if len(calls) >= CALLS_PER_MINUTE:
        raise ToolRefused(
            f"Robin allows {CALLS_PER_MINUTE} calls a minute. "
            f"Try again in {int(60 - (now - calls[0])) + 1} seconds.")
    calls.append(now)
    if len(_recent_calls) > 1000:
        for key in [k for k, v in _recent_calls.items() if not v or now - v[-1] > 60]:
            _recent_calls.pop(key, None)


def close_problem(error):
    if error.status_code == 429:
        return "Close is limiting requests right now. Try again in a minute."
    if error.status_code in (401, 403) or "refresh" in str(error).lower():
        return ("Robin can't reach Close with this person's account. "
                "Ask them to sign in to Robin again, then retry.")
    return "Close didn't answer as expected. Try again in a moment."


def _record(grant_id, org_id, tool, record_id, outcome, started):
    """Best effort: a failure here must not hide the tool's own result."""
    try:
        db.session.rollback()  # drop anything a failed tool left behind
        db.session.add(McpToolCall(
            grant_id=grant_id, close_org_id=org_id, tool=tool,
            record_id=str(record_id)[:64] if record_id else None, outcome=outcome,
            duration_ms=int((time.monotonic() - started) * 1000)))
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Could not record MCP call to %s", tool)


# ── For tools ────────────────────────────────────────────────────────────────

def user():
    """The person the app is acting for."""
    return g.mcp_user


def grant():
    return g.mcp_grant


def close_client():
    """Close, as the signed-in person."""
    return CloseClient(g.mcp_user, time_limit=CLOSE_TIME_LIMIT)
