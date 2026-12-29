"""
Protection against cross-site request forgery, for forms that opt in.

Put ``{{ csrf_field() }}`` in the form and call ``check_csrf()`` first thing in
the route that receives it.
"""
import hmac
import secrets

from flask import abort, request, session
from markupsafe import Markup

FIELD = "csrf_token"


def csrf_field():
    if FIELD not in session:
        session[FIELD] = secrets.token_urlsafe(32)
    return Markup('<input type="hidden" name="{}" value="{}">').format(FIELD, session[FIELD])


def check_csrf():
    expected = session.get(FIELD, "")
    sent = request.form.get(FIELD, "")
    if not expected or not hmac.compare_digest(expected.encode(), sent.encode()):
        abort(400, "This form has expired. Go back, reload the page and try again.")
