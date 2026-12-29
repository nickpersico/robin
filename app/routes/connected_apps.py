from flask import Blueprint, abort, flash, redirect, render_template, url_for
from flask_login import current_user, login_required

from ..csrf import check_csrf
from ..models.oauth import OAuthGrant
from ..services import oauth

connected_apps_bp = Blueprint("connected_apps", __name__)


@connected_apps_bp.after_request
def _no_frames(response):
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response


@connected_apps_bp.route("/connected-apps")
@login_required
def index():
    """AI apps connected to Robin. Admins see everyone's in their organization."""
    return render_template("connected_apps/index.html", grants=oauth.visible_grants(current_user).all())


@connected_apps_bp.route("/connected-apps/<grant_id>/disconnect", methods=["POST"])
@login_required
def disconnect(grant_id):
    check_csrf()
    grant = oauth.visible_grants(current_user).filter(OAuthGrant.id == grant_id).first()
    if grant is None:
        abort(404)
    name = grant.client.name
    oauth.revoke_grant(grant)
    flash(f"{name} is disconnected and can no longer use Robin.", "success")
    return redirect(url_for("connected_apps.index"))
