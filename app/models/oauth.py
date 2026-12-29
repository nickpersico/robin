"""
Tables behind Robin's own OAuth sign-in for MCP clients (Claude, ChatGPT, ...).

These are separate from the Close tokens on ``users``: a client only ever gets
Robin's tokens. Codes, tokens and client secrets are stored as SHA-256 hashes.
"""
from datetime import datetime

from ..extensions import db
from ..utils import generate_id

SCOPE_READ = "robin.read"
SCOPE_WRITE = "robin.write"

# How a client identified itself.
REGISTERED_BY_URL = "cimd"      # its client_id is a web address we fetched
REGISTERED_BY_REQUEST = "dcr"   # it signed itself up at /oauth/register

TOKEN_ACCESS = "access"
TOKEN_REFRESH = "refresh"


class OAuthClient(db.Model):
    """An app that can ask people to connect it to Robin."""

    __tablename__ = "oauth_clients"

    id = db.Column(db.String(20), primary_key=True, default=lambda: generate_id("oc"))
    client_id = db.Column(db.String(512), nullable=False, unique=True)
    registration = db.Column(db.String(8), nullable=False)

    # Chosen by the client itself. Never proof of who it is.
    name = db.Column(db.String(128), nullable=False)
    redirect_uris = db.Column(db.JSON, nullable=False)

    token_endpoint_auth_method = db.Column(db.String(32), nullable=False, default="none")
    secret_hash = db.Column(db.String(64))

    # Where a registration came from, for rate limiting.
    registered_from = db.Column(db.String(64))
    # When a fetched client document must be fetched again.
    metadata_expires_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    grants = db.relationship("OAuthGrant", back_populates="client", lazy="dynamic")

    @property
    def is_url_client(self):
        return self.registration == REGISTERED_BY_URL


class OAuthGrant(db.Model):
    """
    One connection: a person let one client act for them in one organization.

    The organization is the user's, because a ``User`` row belongs to exactly
    one. Connecting again makes a new row, so two installs of the same client
    don't sign each other out.
    """

    __tablename__ = "oauth_grants"

    id = db.Column(db.String(20), primary_key=True, default=lambda: generate_id("og"))
    client_pk = db.Column(db.String(20), db.ForeignKey("oauth_clients.id"), nullable=False, index=True)
    user_id = db.Column(db.String(20), db.ForeignKey("users.id"), nullable=False, index=True)
    # Space-separated, as in OAuth.
    scope = db.Column(db.String(128), nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime)
    # Moves forward each time the client refreshes its token.
    expires_at = db.Column(db.DateTime, nullable=False)
    revoked_at = db.Column(db.DateTime)

    client = db.relationship("OAuthClient", back_populates="grants")
    user = db.relationship("User")

    @property
    def is_live(self):
        return self.revoked_at is None and self.expires_at > datetime.utcnow()

    @property
    def includes_write(self):
        """Whether the person agreed to changes. Says nothing about their role."""
        return SCOPE_WRITE in self.scope.split()

    @property
    def can_write(self):
        """
        Whether this connection may change anything right now. The scope is a
        ceiling, so the person must also be allowed to in the app.
        """
        return self.includes_write and self.user.can_make_changes


class OAuthCode(db.Model):
    """A one-time code, swapped for tokens right after someone approves."""

    __tablename__ = "oauth_codes"

    code_hash = db.Column(db.String(64), primary_key=True)
    client_pk = db.Column(db.String(20), db.ForeignKey("oauth_clients.id"), nullable=False, index=True)
    user_id = db.Column(db.String(20), db.ForeignKey("users.id"), nullable=False)
    scope = db.Column(db.String(128), nullable=False)
    redirect_uri = db.Column(db.Text, nullable=False)
    code_challenge = db.Column(db.String(128), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    # Set once the code is used, so a second use can end the connection.
    grant_id = db.Column(db.String(20), db.ForeignKey("oauth_grants.id"))

    client = db.relationship("OAuthClient")
    user = db.relationship("User")
    grant = db.relationship("OAuthGrant")


class OAuthToken(db.Model):
    """An access or refresh token belonging to a connection."""

    __tablename__ = "oauth_tokens"

    token_hash = db.Column(db.String(64), primary_key=True)
    grant_id = db.Column(db.String(20), db.ForeignKey("oauth_grants.id"), nullable=False, index=True)
    kind = db.Column(db.String(8), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    # Refresh tokens only: when it was swapped for a new one.
    replaced_at = db.Column(db.DateTime)

    grant = db.relationship("OAuthGrant")
