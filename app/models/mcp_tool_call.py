from datetime import datetime

from ..extensions import db
from ..utils import generate_id

OUTCOME_OK = "ok"
OUTCOME_REFUSED = "refused"   # the request broke a rule, and the app was told why
OUTCOME_FAILED = "failed"     # something went wrong in Robin


class McpToolCall(db.Model):
    """
    One tool call by a connected app: who, through which app, on what, and how
    it went. Holds no tokens, filters or lead details.
    """

    __tablename__ = "mcp_tool_calls"

    id = db.Column(db.String(20), primary_key=True, default=lambda: generate_id("tc"))
    called_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    grant_id = db.Column(db.String(20), db.ForeignKey("oauth_grants.id"), nullable=False, index=True)
    # Also on the connection, but copied so support can filter by organization.
    close_org_id = db.Column(db.String(64), nullable=False, index=True)

    tool = db.Column(db.String(64), nullable=False)
    # The Group or Lead List the call was about, if it named one.
    record_id = db.Column(db.String(64))
    outcome = db.Column(db.String(16), nullable=False)
    duration_ms = db.Column(db.Integer, nullable=False)

    grant = db.relationship("OAuthGrant")
