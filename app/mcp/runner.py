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
from contextlib import asynccontextmanager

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

# How many tools may run at once, and how many tokens may be checked at once.
# They are separate so that tools waiting on Close can't stop others signing in.
# With the website's 4 threads and the lead check that is 10 database
# connections. SQLAlchemy allows 15, and a token refresh briefly needs a second.
MCP_THREADS = 3
_threads = anyio.CapacityLimiter(MCP_THREADS)
IDENTITY_THREADS = 2
_identity_threads = anyio.CapacityLimiter(IDENTITY_THREADS)

# Per connection, so one busy app can't take every thread.
CALLS_PER_MINUTE = 60
CALLS_AT_ONCE = 2
CALLS_IN_LINE = 10
LONGEST_WAIT = 30

# The longest a tool spends on Close in total, in seconds.
CLOSE_TIME_LIMIT = 25

# The connection behind the current request, set by the endpoint.
current_grant_id = contextvars.ContextVar("current_grant_id")

# When each connection made its recent calls. Robin runs as one process.
_recent_calls = {}
# Connections with calls under way: ``{grant_id: [limiter, how many calls]}``.
# Both are only touched on the event loop, so they need no lock.
_slots = {}


class ToolRefused(Exception):
    """The call can't be done as asked. The message tells the app what to do."""


async def check_identity(app, fn, *args):
    """Run a quick token check, without waiting behind tools."""
    return await _in_app_thread(app, _identity_threads, fn, *args)


async def _in_app_thread(app, limiter, fn, *args):
    """Run blocking ``fn`` in a worker thread, inside Flask's app context."""
    def run():
        with app.app_context():
            return fn(*args)
    return await anyio.to_thread.run_sync(run, limiter=limiter)


def add_tool(server, app, fn, title, record=None):
    """
    Offer ``fn`` as a read-only tool. Its name, arguments and docstring are what
    the AI app sees. ``record`` names the argument that says what it's about.
    """
    @functools.wraps(fn)
    async def call(**arguments):
        grant_id = current_grant_id.get()
        # Not recorded, so that a looping app can't fill the call record.
        _check_rate(grant_id)
        async with _slot(grant_id):
            return await _in_app_thread(app, _threads, _run, fn, arguments, record, grant_id)

    server.add_tool(
        call, title=title, description=inspect.cleandoc(fn.__doc__), structured_output=True,
        annotations=ToolAnnotations(
            title=title, read_only_hint=True, destructive_hint=False,
            idempotent_hint=True, open_world_hint=False),
    )


@asynccontextmanager
async def _slot(grant_id):
    """Wait for this connection's turn to run a tool."""
    slot = _slots.setdefault(grant_id, [anyio.CapacityLimiter(CALLS_AT_ONCE), 0])
    if slot[1] >= CALLS_AT_ONCE + CALLS_IN_LINE:
        raise ToolError("Robin is still working on this app's earlier calls. Wait for them to finish.")
    slot[1] += 1
    try:
        # Each call is its own borrower, even if the SDK runs several in one task.
        me = object()
        with anyio.move_on_after(LONGEST_WAIT):
            await slot[0].acquire_on_behalf_of(me)
        if me not in slot[0].statistics().borrowers:
            raise ToolError("Robin is busy right now. Try again in a minute.")
        try:
            yield
        finally:
            slot[0].release_on_behalf_of(me)
    finally:
        slot[1] -= 1
        if not slot[1]:
            _slots.pop(grant_id, None)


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
        raise ToolError(
            f"Robin allows {CALLS_PER_MINUTE} calls a minute. "
            f"Try again in {int(60 - (now - calls[0])) + 1} seconds.")
    calls.append(now)
    if len(_recent_calls) > 1000:
        for key in [k for k, v in _recent_calls.items() if not v or now - v[-1] > 60]:
            _recent_calls.pop(key, None)


def close_problem(error):
    if error.status_code == 429:
        return "Close is limiting requests right now. Try again in a minute."
    # A failed refresh is only the person's problem if Close turned it down.
    # Timeouts, outages and a read-only database pass on their own.
    refused_refresh = error.status_code == 400 and str(error).startswith("Token refresh")
    if error.status_code == 401 or refused_refresh or "no refresh token" in str(error):
        return ("Robin can't reach Close with this person's account. "
                "Ask them to sign in to Robin again, then retry.")
    if error.status_code == 403:
        return "This person's Close account isn't allowed to see that."
    return "Close didn't answer as expected, or took too long. Try again in a moment."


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
