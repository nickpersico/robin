"""
Production entry point: the Flask site served by an async (ASGI) server.

Flask itself is not async, so each request runs in one of a fixed set of
threads. For local development, ``python run.py`` still works.
"""
from a2wsgi import WSGIMiddleware

from run import app as flask_app

# How many website requests can run at once. Each can hold two database
# connections, so keep twice this number under SQLAlchemy's default pool
# limit of 15.
WEB_THREADS = 4

app = WSGIMiddleware(flask_app, workers=WEB_THREADS)
