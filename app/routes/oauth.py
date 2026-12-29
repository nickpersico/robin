"""
Robin's OAuth endpoints for MCP clients.

A client finds these through the two ``/.well-known`` documents, sends the
person to ``/oauth/authorize`` to approve it, then swaps the code it gets back
for Robin tokens at ``/oauth/token``. The rules are in app/services/oauth.py.
"""
import base64
import binascii
from datetime import timezone
from urllib.parse import unquote_plus, urlencode, urlsplit

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user

from ..csrf import check_csrf
from ..models.oauth import SCOPE_READ, SCOPE_WRITE
from ..services import oauth
from ..services.oauth import OAuthError

oauth_bp = Blueprint("oauth", __name__)

MAX_BODY_BYTES = 32 * 1024
# The sign-in flow keeps this address in the session cookie, which browsers
# limit to 4 KB.
MAX_AUTHORIZE_QUERY = 2500

# Endpoints a client's own code calls, rather than a person's browser page.
_API_ENDPOINTS = {
    "oauth.server_metadata", "oauth.resource_metadata",
    "oauth.register", "oauth.token", "oauth.revoke",
}


@oauth_bp.before_request
def _before():
    if not current_app.config["MCP_ENABLED"]:
        abort(404)
    if request.endpoint in _API_ENDPOINTS:
        request.max_content_length = MAX_BODY_BYTES


@oauth_bp.after_request
def _headers(response):
    if request.endpoint in _API_ENDPOINTS:
        # Clients that run in a browser call these from their own site. None of
        # them read cookies, so any site may.
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, MCP-Protocol-Version"
        if request.method == "POST":
            response.headers["Cache-Control"] = "no-store"
    else:
        # Another site must not be able to show the consent page in a frame and
        # trick someone into clicking it.
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
    return response


@oauth_bp.errorhandler(OAuthError)
def _oauth_error(e):
    response = jsonify({"error": e.error, "error_description": e.description})
    response.status_code = e.status
    if e.status == 401:
        response.headers["WWW-Authenticate"] = 'Basic realm="Robin"'
    return response


# ── Discovery ────────────────────────────────────────────────────────────────

@oauth_bp.route("/.well-known/oauth-authorization-server")
def server_metadata():
    base = oauth.issuer()
    return jsonify({
        "issuer": base,
        "authorization_endpoint": base + url_for("oauth.authorize"),
        "token_endpoint": base + url_for("oauth.token"),
        "registration_endpoint": base + url_for("oauth.register"),
        "revocation_endpoint": base + url_for("oauth.revoke"),
        "scopes_supported": list(oauth.SCOPES),
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(oauth.AUTH_METHODS),
        "revocation_endpoint_auth_methods_supported": list(oauth.AUTH_METHODS),
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    })


@oauth_bp.route("/.well-known/oauth-protected-resource")
@oauth_bp.route("/.well-known/oauth-protected-resource/mcp")
def resource_metadata():
    return jsonify({
        "resource": oauth.mcp_url(),
        "resource_name": "Robin",
        "authorization_servers": [oauth.issuer()],
        "scopes_supported": list(oauth.SCOPES),
        "bearer_methods_supported": ["header"],
    })


# ── Consent page ─────────────────────────────────────────────────────────────

@oauth_bp.route("/oauth/authorize", methods=["GET", "POST"])
def authorize():
    """
    Ask the signed-in person whether a client may use Robin for them. The form
    posts back to this same address, so every check runs again on approval.
    """
    if len(request.query_string) > MAX_AUTHORIZE_QUERY:
        return _refuse("The app's request is too long.")
    # Sign in first: checking a client can mean fetching its web address, which
    # strangers must not be able to make Robin do.
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login", next=_this_request()))

    args = request.args
    if any(len(values) > 1 for _, values in args.lists()):
        return _refuse("The app's request repeats a setting.")

    # Read before find_client, which may end the database transaction.
    user = current_user._get_current_object()
    try:
        client = oauth.find_client(args.get("client_id"))
    except OAuthError as e:
        return _refuse(e.description)
    redirect_uri = args.get("redirect_uri", "")
    if not oauth.redirect_uri_matches(client, redirect_uri):
        return _refuse("The app asked to send you to an address it didn't register.")

    # From here the client can be told what went wrong. The person follows the
    # link themselves, so Robin never bounces anyone to an unapproved site.
    problem = _request_problem(args)
    if problem:
        error, message = problem
        return _refuse(message, _client_url(redirect_uri, error=error, error_description=message))

    choices = oauth.offered_scopes(args.get("scope"))
    error = None
    if request.method == "POST":
        check_csrf()
        if request.form.get("decision") == "cancel":
            return redirect(_client_url(
                redirect_uri, error="access_denied", error_description="The person chose not to connect."))
        choice = request.form.get("scope")
        if request.form.get("user_id") != user.id:
            # They switched organization in another tab after opening this page.
            error = "You changed teams since opening this page. Check the details and try again."
        elif choice not in choices:
            error = "Choose what this app can do."
        elif choice == SCOPE_WRITE and not user.can_make_changes:
            error = "You can only connect with read-only access until an admin approves your account."
        else:
            code = oauth.create_code(client, user, choice, redirect_uri, args["code_challenge"])
            return redirect(_client_url(redirect_uri, code=code))

    return render_template(
        "oauth/consent.html",
        hide_nav=True,
        client=client,
        client_host=urlsplit(client.client_id).hostname if client.is_url_client else None,
        redirect_uri=redirect_uri,
        redirect_host=urlsplit(redirect_uri).hostname,
        is_local=oauth.is_loopback(redirect_uri),
        choices=choices,
        read_scope=SCOPE_READ,
        write_scope=SCOPE_WRITE,
        error=error,
        form_action=_this_request(),
        switch_url=url_for("auth.login", next=_this_request()),
    ), 400 if error else 200


def _this_request():
    return url_for("oauth.authorize") + "?" + request.query_string.decode("ascii", "replace")


def _request_problem(args):
    if args.get("response_type") != "code":
        return "unsupported_response_type", "The app asked for a kind of sign-in Robin doesn't support."
    if args.get("code_challenge_method") != "S256" or not oauth.valid_code_challenge(args.get("code_challenge")):
        return "invalid_request", "The app didn't secure its request. Robin needs PKCE with S256."
    if args.get("resource") and not oauth.is_our_resource(args["resource"]):
        return "invalid_target", "The app asked for access to a different server."
    return None


def _client_url(redirect_uri, **params):
    """The client's return address with the outcome added."""
    if request.args.get("state"):
        params["state"] = request.args["state"]
    params["iss"] = oauth.issuer()
    return redirect_uri + ("&" if urlsplit(redirect_uri).query else "?") + urlencode(params)


def _refuse(message, return_url=None):
    return render_template(
        "oauth/error.html", hide_nav=True, message=message, return_url=return_url,
        return_host=urlsplit(return_url).hostname if return_url else None,
    ), 400


# ── Endpoints for clients ────────────────────────────────────────────────────

@oauth_bp.route("/oauth/register", methods=["POST"])
def register():
    # Fly sets this header itself, so a caller can't choose its value.
    source = request.headers.get("Fly-Client-IP") or request.remote_addr
    client, secret = oauth.register_client(request.get_json(force=True, silent=True), source)
    body = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.replace(tzinfo=timezone.utc).timestamp()),
        "client_name": client.name,
        "redirect_uris": client.redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": client.token_endpoint_auth_method,
        "scope": " ".join(oauth.SCOPES),
    }
    if secret:
        body.update(client_secret=secret, client_secret_expires_at=0)
    return make_response(jsonify(body), 201)


@oauth_bp.route("/oauth/token", methods=["POST"])
def token():
    form = _form()
    client = _calling_client(form)
    if form.get("resource") and not oauth.is_our_resource(form["resource"]):
        raise OAuthError("invalid_target", "The resource must be " + oauth.mcp_url())
    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        return jsonify(oauth.redeem_code(
            client, form.get("code"), form.get("code_verifier"), form.get("redirect_uri")))
    if grant_type == "refresh_token":
        return jsonify(oauth.refresh_tokens(client, form.get("refresh_token")))
    raise OAuthError("unsupported_grant_type", "Use authorization_code or refresh_token.")


@oauth_bp.route("/oauth/revoke", methods=["POST"])
def revoke():
    form = _form()
    oauth.revoke_token(_calling_client(form), form.get("token"))
    return "", 200


def _form():
    if any(len(values) > 1 for _, values in request.form.lists()):
        raise OAuthError("invalid_request", "A parameter was sent more than once.")
    return request.form


def _calling_client(form):
    """Work out which client is calling, from the header or the form."""
    header = request.headers.get("Authorization", "")
    if header[:6].lower() == "basic ":
        try:
            client_id, _, secret = base64.b64decode(header[6:], validate=True).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError):
            raise OAuthError("invalid_client", "The Authorization header isn't valid.", 401)
        return oauth.authenticate_client(unquote_plus(client_id), unquote_plus(secret))
    return oauth.authenticate_client(form.get("client_id"), form.get("client_secret"))
