from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import login_required, current_user

from ..models.rotation import Rotation
from ..services import groups
from ..services.close_api import CloseClient, CloseAPIError
from ..services.errors import ValidationError

rotations_bp = Blueprint("rotations", __name__)


def _get_rotation_or_404(rotation_id: str) -> Rotation:
    rotation = groups.get_group(current_user.close_org_id, rotation_id)
    if rotation is None:
        abort(404)
    return rotation


def _submitted_group():
    """The name, description and ordered member IDs from the posted form."""
    return {
        "name": request.form.get("name", ""),
        "description": request.form.get("description", ""),
        "member_ids": request.form.getlist("member_ids"),
    }


# ---------------------------------------------------------------------------
# List (Groups dashboard)
# ---------------------------------------------------------------------------


@rotations_bp.route("/")
@login_required
def list_rotations():
    rotations = groups.list_groups(current_user.close_org_id, newest_first=True)
    for r in rotations:
        r.lead_list_count = r.current_lead_lists.count()
        r.last_assignment_at = groups.last_assignment_at(r)
    return render_template("rotations/list.html", rotations=rotations)


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@rotations_bp.route("/new", methods=["GET", "POST"])
@login_required
def create_rotation():
    org_users = []
    error = None
    try:
        client = CloseClient(current_user)
        org_users = client.get_active_org_members()
    except CloseAPIError as e:
        error = str(e)

    if request.method == "POST":
        try:
            rotation = groups.create_group(current_user, org_users=org_users, **_submitted_group())
            return redirect(url_for("rotations.view_rotation", rotation_id=rotation.id))
        except ValidationError as e:
            flash(str(e), "error")

    existing_ids = request.form.getlist("member_ids") if request.method == "POST" else []
    return render_template(
        "rotations/create.html",
        org_users=org_users,
        existing_ids=existing_ids,
        error=error,
    )


# ---------------------------------------------------------------------------
# View / Detail
# ---------------------------------------------------------------------------


@rotations_bp.route("/<rotation_id>")
@login_required
def view_rotation(rotation_id: int):
    rotation = _get_rotation_or_404(rotation_id)
    member_counts = {m.id: m.assignment_count for m in rotation.members}
    lead_lists = rotation.current_lead_lists.order_by("created_at").all()
    return render_template(
        "rotations/detail.html",
        rotation=rotation,
        member_counts=member_counts,
        lead_lists=lead_lists,
    )


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


@rotations_bp.route("/<rotation_id>/edit", methods=["GET", "POST"])
@login_required
def edit_rotation(rotation_id: int):
    rotation = _get_rotation_or_404(rotation_id)

    org_users = []
    error = None
    try:
        client = CloseClient(current_user)
        org_users = client.get_active_org_members()
    except CloseAPIError as e:
        error = str(e)

    if request.method == "POST":
        try:
            groups.update_group(rotation, org_users=org_users, **_submitted_group())
            return redirect(url_for("rotations.view_rotation", rotation_id=rotation.id))
        except ValidationError as e:
            flash(str(e), "error")

    existing_ids = request.form.getlist("member_ids") if request.method == "POST" else [
        m.close_user_id for m in rotation.members
    ]
    return render_template(
        "rotations/edit.html",
        rotation=rotation,
        org_users=org_users,
        existing_ids=existing_ids,
        error=error,
    )


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


@rotations_bp.route("/<rotation_id>/delete", methods=["POST"])
@login_required
def delete_rotation(rotation_id: int):
    rotation = _get_rotation_or_404(rotation_id)
    groups.delete_group(rotation)
    return redirect(url_for("main.index"))


# ---------------------------------------------------------------------------
# Inline create (JSON API used by the Lead List create modal)
# ---------------------------------------------------------------------------


@rotations_bp.route("/api/create", methods=["POST"])
@login_required
def api_create_rotation():
    """
    Create a Group from an AJAX request. Returns JSON so the caller (e.g. the
    "Create a group" modal on the Lead List page) can splice the new group
    into a dropdown without a full page reload.

    Body: form-encoded (so it matches existing fetch() / FormData usage):
      name=...&description=...&member_ids=u1&member_ids=u2
    """
    if not current_user.can_make_changes:
        return jsonify({"ok": False, "error": "Your account is pending approval."}), 403

    submitted = _submitted_group()
    try:
        # Before calling Close, so a bad form gets its own message.
        groups.validate_group(submitted["name"], submitted["member_ids"])
        org_users = CloseClient(current_user).get_active_org_members()
        rotation = groups.create_group(current_user, org_users=org_users, **submitted)
    except ValidationError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except CloseAPIError as e:
        return jsonify({"ok": False, "error": f"Could not load org users: {e}"}), 502

    return jsonify({"ok": True, "group": {"id": rotation.id, "name": rotation.name}})
