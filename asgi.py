"""
Production entry point: the Flask site and Robin's MCP server, served together
by an async (ASGI) server.

Flask itself is not async, so each website request runs in one of a fixed set
of threads. For local development, ``python run.py`` still works, without the
MCP server.
"""
from contextlib import asynccontextmanager

from a2wsgi import WSGIMiddleware
from starlette.applications import Starlette
from starlette.routing import Mount, Route

from run import app as flask_app

# How many website requests can run at once. Each can hold two database
# connections; see also MCP_THREADS in app/mcp/runner.py.
WEB_THREADS = 4

site = WSGIMiddleware(flask_app, workers=WEB_THREADS)


def build(mcp_enabled):
    """The whole app. With MCP off, /mcp is the website's own 404 page."""
    if not mcp_enabled:
        return site
    # Loaded only when needed: the MCP library takes about 40 MB of memory.
    from app.mcp.endpoint import McpEndpoint
    mcp = McpEndpoint(flask_app)

    @asynccontextmanager
    async def lifespan(_app):
        async with mcp.running():
            yield

    return Starlette(routes=[Route("/mcp", mcp), Mount("/", site)], lifespan=lifespan)


app = build(flask_app.config["MCP_ENABLED"])
