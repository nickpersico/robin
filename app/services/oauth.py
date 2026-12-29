"""
Robin's OAuth rules for MCP clients: who may ask, what they get, and when a
connection ends. The web routes are in app/routes/oauth.py.

Every token is random and long, so a plain SHA-256 is enough to store it safely.
"""
import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import unicodedata
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from flask import current_app
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models.mcp_tool_call import McpToolCall
from ..models.oauth import (
    REGISTERED_BY_REQUEST,
    REGISTERED_BY_URL,
    SCOPE_READ,
    SCOPE_WRITE,
    TOKEN_ACCESS,
    TOKEN_REFRESH,
    OAuthClient,
    OAuthCode,
    OAuthGrant,
    OAuthToken,
)
from ..models.user import User
from .client_metadata import ClientMetadataError, fetch_client_document, is_client_url

SCOPES = (SCOPE_READ, SCOPE_WRITE)

CODE_LIFE = timedelta(minutes=5)
ACCESS_TOKEN_LIFE = timedelta(hours=1)
REFRESH_TOKEN_LIFE = timedelta(days=60)
# A client whose connection dropped mid-refresh may retry with its old token.
REFRESH_RETRY_WINDOW = timedelta(seconds=60)
# How long a replaced refresh token is remembered, to spot someone replaying it.
REPLACED_TOKEN_MEMORY = timedelta(days=7)
UNUSED_REGISTRATION_LIFE = timedelta(days=7)
# How long to keep the record of what connected apps did.
TOOL_CALL_MEMORY = timedelta(days=90)

# Hosted AI apps register clients for all their customers from a few shared servers.
REGISTRATIONS_PER_HOUR = 100

SECRET_METHODS = ("client_secret_basic", "client_secret_post")
AUTH_METHODS = ("none", *SECRET_METHODS)
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
MAX_REDIRECT_URIS = 20


class OAuthError(Exception):
    """An error to report to the client, using OAuth's error codes."""

    def __init__(self, error, description, status=400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


# ── Addresses ────────────────────────────────────────────────────────────────

def issuer():
    return current_app.config["PUBLIC_URL"]


def mcp_url():
    """The address of Robin's MCP server, which every token is limited to."""
    return issuer() + "/mcp"


def is_our_resource(value):
    """Whether a client's ``resource`` means Robin's MCP server."""
    try:
        sent, ours = urlsplit(value), urlsplit(mcp_url())
    except ValueError:
        return False
    return (
        sent.scheme.lower() == ours.scheme
        and sent.netloc.lower() == ours.netloc
        and sent.path.rstrip("/") == ours.path
        and not sent.query and "#" not in value
    )


# ── Clients ──────────────────────────────────────────────────────────────────

def redirect_uri_allowed(uri):
    """HTTPS addresses, plus plain HTTP for an app on the person's computer."""
    if not isinstance(uri, str) or len(uri) > 2000 or not re.fullmatch(r"[!-\[\]-~]+", uri):
        return False
    try:
        parts = urlsplit(uri)
        parts.port  # raises if it isn't a number
    except ValueError:
        return False
    if not parts.hostname or "@" in parts.netloc or "#" in uri:
        return False
    return parts.scheme == "https" or is_loopback(uri)


def is_loopback(uri):
    parts = urlsplit(uri)
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def redirect_uri_matches(client, uri):
    """
    Exact match, except that a local address may use any port, because desktop
    apps pick a free one each time (RFC 8252, section 7.3).
    """
    if not redirect_uri_allowed(uri):
        return False
    if uri in client.redirect_uris:
        return True
    return is_loopback(uri) and any(
        is_loopback(known) and _without_port(known) == _without_port(uri)
        for known in client.redirect_uris
    )


def _without_port(uri):
    parts = urlsplit(uri)
    return parts.hostname, parts.path, parts.query


def clean_name(value):
    """A client's own name, made safe to show: one short line, no hidden characters."""
    if not isinstance(value, str):
        return ""
    visible = "".join(
        " " if ch.isspace() else ch for ch in value[:500]
        if ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    return " ".join(visible.split())[:80]


def _usable_redirect_uris(value):
    if not isinstance(value, list) or not 0 < len(value) <= MAX_REDIRECT_URIS:
        return []
    return [uri for uri in value if redirect_uri_allowed(uri)]


def register_client(metadata, source):
    """
    Dynamic Client Registration. Returns ``(client, secret)``; the secret is
    None for clients that don't use one. Registering gives no access.
    """
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "Send a JSON object.")

    source = _rate_limit_key(source)
    recent = OAuthClient.query.filter(
        OAuthClient.registered_from == source,
        OAuthClient.created_at > datetime.utcnow() - timedelta(hours=1),
    ).count()
    if recent >= REGISTRATIONS_PER_HOUR:
        raise OAuthError("temporarily_unavailable", "Too many registrations. Try again in an hour.", 429)

    # Leave out addresses Robin doesn't accept, such as custom app schemes, so
    # a client that also lists a usable one can still connect. The reply says
    # which were kept.
    redirect_uris = _usable_redirect_uris(metadata.get("redirect_uris"))
    if not redirect_uris:
        raise OAuthError(
            "invalid_redirect_uri",
            f"Send 1 to {MAX_REDIRECT_URIS} redirect_uris, using https, or http on localhost.",
        )

    method = metadata.get("token_endpoint_auth_method") or "client_secret_basic"
    if method not in AUTH_METHODS:
        raise OAuthError("invalid_client_metadata",
                         f"token_endpoint_auth_method must be one of: {', '.join(AUTH_METHODS)}.")
    for field, needed in (("grant_types", "authorization_code"), ("response_types", "code")):
        value = metadata.get(field)
        if value is not None and (not isinstance(value, list) or needed not in value):
            raise OAuthError("invalid_client_metadata", f"{field} must include {needed}.")

    secret = secrets.token_urlsafe(32) if method in SECRET_METHODS else None
    client = OAuthClient(
        client_id="robin_client_" + secrets.token_urlsafe(24),
        registration=REGISTERED_BY_REQUEST,
        name=clean_name(metadata.get("client_name")) or "Unnamed app",
        redirect_uris=redirect_uris,
        token_endpoint_auth_method=method,
        secret_hash=_hash(secret) if secret else None,
        registered_from=source,
    )
    db.session.add(client)
    db.session.commit()
    return client, secret


def _rate_limit_key(address):
    """One IPv6 customer usually has a whole /64, so count that as one source."""
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return "unknown"
    if ip.version == 6:
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


def find_client(client_id):
    """
    The client asking for access, or raise ``OAuthError``.

    For a client identified by a web address this may fetch that address, so
    only call it for a signed-in person.
    """
    client = OAuthClient.query.filter_by(client_id=client_id).first() if client_id else None
    if client is not None and not client.is_url_client:
        return client
    if not is_client_url(client_id or ""):
        raise OAuthError("invalid_client", "Robin doesn't recognize this app. Try connecting it again.")
    if client is not None and client.metadata_expires_at > datetime.utcnow():
        return client

    # Don't hold a database connection while waiting for someone else's server.
    db.session.rollback()
    try:
        document, cache_seconds = fetch_client_document(client_id)
    except ClientMetadataError as e:
        raise OAuthError("invalid_client", str(e))

    name = clean_name(document.get("client_name"))
    redirect_uris = _usable_redirect_uris(document.get("redirect_uris"))
    # A public document can't hold a secret. Clients that could sign their
    # requests instead see from Robin's metadata that it accepts "none".
    if (not name or not redirect_uris or "client_secret" in document
            or str(document.get("token_endpoint_auth_method")).startswith("client_secret")):
        raise OAuthError("invalid_client", "The app's details are missing something Robin needs.")

    client = OAuthClient.query.filter_by(client_id=client_id).first()
    if client is None:
        client = OAuthClient(client_id=client_id, registration=REGISTERED_BY_URL)
        db.session.add(client)
    client.name = name
    client.redirect_uris = redirect_uris
    client.token_endpoint_auth_method = "none"
    client.metadata_expires_at = datetime.utcnow() + timedelta(seconds=cache_seconds)
    try:
        db.session.commit()
    except IntegrityError:
        # Someone else connected the same new client at the same moment.
        db.session.rollback()
        client = OAuthClient.query.filter_by(client_id=client_id).one()
    return client


def authenticate_client(client_id, secret):
    """
    The client calling the token endpoint, or raise ``OAuthError``. A client
    with a secret may send it either way, whichever it registered for.
    """
    client = OAuthClient.query.filter_by(client_id=client_id).first() if client_id else None
    if client is None or not _same(client.secret_hash or "", _hash(secret) if secret else ""):
        raise OAuthError("invalid_client", "Unknown client or wrong client credentials.", 401)
    return client


# ── Approving ────────────────────────────────────────────────────────────────

def offered_scopes(requested):
    """
    The choices to show, given the scopes a client asked for. Never more than
    it asked for; both when it named none that Robin knows.
    """
    asked = [s for s in SCOPES if s in (requested or "").split()]
    if not asked:
        return list(SCOPES)
    # Write includes read, so asking for write alone still allows "read only".
    return list(SCOPES) if SCOPE_WRITE in asked else [SCOPE_READ]


def valid_code_challenge(value):
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{43}", value or ""))


def create_code(client, user, choice, redirect_uri, code_challenge):
    """Record an approval and return the one-time code to send to the client."""
    code = "robin_code_" + secrets.token_urlsafe(32)
    db.session.add(OAuthCode(
        code_hash=_hash(code),
        client_pk=client.id,
        user_id=user.id,
        scope=" ".join(SCOPES) if choice == SCOPE_WRITE else SCOPE_READ,
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
        expires_at=datetime.utcnow() + CODE_LIFE,
    ))
    db.session.commit()
    return code


# ── Tokens ───────────────────────────────────────────────────────────────────

_BAD_CODE = "This code is invalid, expired or already used."
_BAD_REFRESH = "This refresh token is invalid, expired or already used."


def redeem_code(client, code, verifier, redirect_uri=None):
    """Swap a one-time code for a new connection's tokens."""
    row = (
        OAuthCode.query.filter_by(code_hash=_hash(code or ""), client_pk=client.id)
        .with_for_update().first()
    )
    if row is None:
        raise OAuthError("invalid_grant", _BAD_CODE)
    if row.grant_id:
        # Used twice, so someone else may have it. End what it opened.
        revoke_grant(row.grant)
        raise OAuthError("invalid_grant", _BAD_CODE)
    if row.expires_at <= datetime.utcnow() or row.user.is_suspended:
        raise OAuthError("invalid_grant", _BAD_CODE)
    if redirect_uri and redirect_uri != row.redirect_uri:
        raise OAuthError("invalid_grant", "The redirect_uri doesn't match.")
    if not _verifier_matches(verifier, row.code_challenge):
        raise OAuthError("invalid_grant", "The code_verifier doesn't match.")

    grant = OAuthGrant(client_pk=client.id, user_id=row.user_id, scope=row.scope,
                       expires_at=datetime.utcnow() + REFRESH_TOKEN_LIFE)
    db.session.add(grant)
    db.session.flush()
    row.grant_id = grant.id
    return _issue_tokens(grant)


def refresh_tokens(client, refresh_token):
    """Swap a refresh token for a new pair. Each one works once."""
    row = (
        OAuthToken.query.filter_by(token_hash=_hash(refresh_token or ""), kind=TOKEN_REFRESH)
        .with_for_update().first()
    )
    now = datetime.utcnow()
    if (row is None or row.grant.client_pk != client.id or not row.grant.is_live
            or row.expires_at <= now or row.grant.user.is_suspended):
        raise OAuthError("invalid_grant", _BAD_REFRESH)
    if row.replaced_at and now - row.replaced_at > REFRESH_RETRY_WINDOW:
        # An old token came back, so it may have been copied. End the connection.
        revoke_grant(row.grant)
        raise OAuthError("invalid_grant", _BAD_REFRESH)

    row.replaced_at = row.replaced_at or now
    row.grant.expires_at = now + REFRESH_TOKEN_LIFE
    return _issue_tokens(row.grant)


def _issue_tokens(grant):
    now = datetime.utcnow()
    access = "robin_at_" + secrets.token_urlsafe(32)
    refresh = "robin_rt_" + secrets.token_urlsafe(32)
    db.session.add_all([
        OAuthToken(token_hash=_hash(access), grant_id=grant.id, kind=TOKEN_ACCESS,
                   expires_at=now + ACCESS_TOKEN_LIFE),
        OAuthToken(token_hash=_hash(refresh), grant_id=grant.id, kind=TOKEN_REFRESH,
                   expires_at=now + REFRESH_TOKEN_LIFE),
    ])
    grant.last_used_at = now
    db.session.commit()
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TOKEN_LIFE.total_seconds()),
        "refresh_token": refresh,
        "scope": grant.scope,
    }


def grant_for_access_token(access_token):
    """
    The live connection behind an access token, or None. Suspended people and
    disconnected apps get None at once, even if the token hasn't expired.
    """
    row = OAuthToken.query.filter_by(
        token_hash=_hash(access_token or ""), kind=TOKEN_ACCESS).first()
    now = datetime.utcnow()
    if (row is None or row.expires_at <= now or not row.grant.is_live
            or row.grant.user.is_suspended):
        return None
    if row.grant.last_used_at is None or now - row.grant.last_used_at > timedelta(minutes=1):
        row.grant.last_used_at = now
        db.session.commit()
    return row.grant


def revoke_token(client, token):
    """The client is signing out. Ends its connection; unknown tokens are fine."""
    row = db.session.get(OAuthToken, _hash(token or ""))
    if row is not None and row.grant.client_pk == client.id:
        revoke_grant(row.grant)


def revoke_grant(grant):
    if grant.revoked_at is None:
        grant.revoked_at = datetime.utcnow()
    db.session.commit()


# ── Connected apps ───────────────────────────────────────────────────────────

def visible_grants(user):
    """Live connections the user may see and end: their own, or an Admin's whole team's."""
    query = (
        OAuthGrant.query.join(User, OAuthGrant.user_id == User.id)
        .filter(OAuthGrant.revoked_at.is_(None), OAuthGrant.expires_at > datetime.utcnow())
    )
    if user.is_admin:
        query = query.filter(User.close_org_id == user.close_org_id)
    else:
        query = query.filter(User.id == user.id)
    return query.order_by(OAuthGrant.last_used_at.desc())


# ── Cleanup ──────────────────────────────────────────────────────────────────

def purge_expired():
    """Delete codes, tokens and registrations that can no longer be used, and old call records."""
    now = datetime.utcnow()
    # Keep used codes for a day, so a late second use still ends the connection.
    OAuthCode.query.filter(OAuthCode.expires_at < now - timedelta(days=1)).delete()
    OAuthToken.query.filter(OAuthToken.expires_at < now).delete()
    OAuthToken.query.filter(OAuthToken.replaced_at < now - REPLACED_TOKEN_MEMORY).delete()
    OAuthClient.query.filter(
        OAuthClient.created_at < now - UNUSED_REGISTRATION_LIFE,
        ~OAuthClient.id.in_(db.session.query(OAuthGrant.client_pk)),
        ~OAuthClient.id.in_(db.session.query(OAuthCode.client_pk)),
    ).delete(synchronize_session=False)
    McpToolCall.query.filter(McpToolCall.called_at < now - TOOL_CALL_MEMORY).delete()
    db.session.commit()


# ── Helpers ──────────────────────────────────────────────────────────────────

def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _same(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


def _verifier_matches(verifier, challenge):
    if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier or ""):
        return False
    digest = hashlib.sha256(verifier.encode()).digest()
    return _same(base64.urlsafe_b64encode(digest).rstrip(b"=").decode(), challenge)
