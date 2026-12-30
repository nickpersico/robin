"""
Top-level routes for Lead Lists.

A Lead List is the operational unit that watches Close for matching leads and
runs configured Actions on each one. Actions are inline columns on the model
(``assign_enabled``/``workflow_enabled``) — at least one must be enabled.
"""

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

from ..models.assignment_log import AssignmentLog
from ..models.lead_list import LeadList, STATUS_ACTIVE, STATUS_PAUSED
from ..services import lead_lists as rules
from ..services.close_api import CloseClient, CloseAPIError
from ..services.errors import ValidationError
from ..services.groups import list_groups

lead_lists_bp = Blueprint("lead_lists", __name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_lead_list_or_404(lead_list_id: str) -> LeadList:
    """Fetch a Lead List and verify it belongs to the current user's org."""
    lead_list = rules.get_lead_list(current_user.close_org_id, lead_list_id)
    if lead_list is None:
        abort(404)
    return lead_list


def _load_close_options():
    """
    Load what the create/edit forms offer from Close. Returns (options, error);
    a part that fails to load is left empty and named in the error.
    """
    options = rules.CloseOptions()
    client = CloseClient(current_user)
    errors = []
    try:
        options.custom_fields = client.get_user_custom_fields()
    except CloseAPIError as e:
        errors.append(f"custom fields: {e}")
    try:
        options.workflows = client.get_workflows()
    except CloseAPIError as e:
        errors.append(f"workflows: {e}")
    try:
        # Also used by the inline "Create a group" modal in the form.
        options.org_users = client.get_active_org_members()
    except CloseAPIError as e:
        errors.append(f"org members: {e}")
    return options, ("; ".join(errors) or None)


def _submitted_settings(options):
    """The settings in the posted form. Raises ValidationError listing every problem."""
    form = request.form

    def value(key):
        return form.get(key, "").strip() or None

    settings = rules.LeadListSettings(
        name=form.get("name", "").strip(),
        filters=None,
        assign_enabled=form.get("assign_enabled") == "1",
        rotation_id=value("rotation_id"),
        custom_field_id=value("custom_field_id"),
        overwrite_existing=form.get("overwrite_existing") == "1",
        workflow_enabled=form.get("workflow_enabled") == "1",
        workflow_id=value("workflow_id"),
        # Empty means "use the assigned member" — only valid when assign is on.
        workflow_run_as_user_id=value("workflow_run_as_user_id"),
    )
    errors = rules.settings_errors(current_user.close_org_id, settings, options)
    try:
        settings.filters = rules.parse_filter_json(value("filters_json"))
    except ValidationError as e:
        errors += e.messages
    if errors:
        raise ValidationError(*errors)
    return settings


# ---------------------------------------------------------------------------
# Index (top-level list)
# ---------------------------------------------------------------------------


@lead_lists_bp.route("/lead-lists/")
@login_required
def index():
    org_id = current_user.close_org_id
    lead_lists = rules.list_lead_lists(org_id, newest_first=True)
    return render_template("lead_lists/index.html", lead_lists=lead_lists)


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@lead_lists_bp.route("/lead-lists/new", methods=["GET", "POST"])
@login_required
def create_lead_list():
    options, error = _load_close_options()

    # Pre-select a rotation if one came in via query string (from Group detail).
    preselect_rotation_id = request.args.get("rotation_id", "").strip()

    if request.method == "POST":
        try:
            lead_list = rules.create_lead_list(
                current_user.close_org_id, _submitted_settings(options), options
            )
            return redirect(url_for("lead_lists.view_lead_list", lead_list_id=lead_list.id))
        except ValidationError as e:
            for msg in e.messages:
                flash(msg, "error")

    return render_template(
        "lead_lists/create.html",
        rotations=list_groups(current_user.close_org_id),
        custom_fields=options.custom_fields,
        workflows=options.workflows,
        org_users=options.org_users,
        preselect_rotation_id=preselect_rotation_id,
        error=error,
    )


# ---------------------------------------------------------------------------
# View / Detail
# ---------------------------------------------------------------------------


@lead_lists_bp.route("/lead-lists/<lead_list_id>")
@login_required
def view_lead_list(lead_list_id: str):
    lead_list = _get_lead_list_or_404(lead_list_id)

    page = request.args.get("page", 1, type=int)
    logs = (
        AssignmentLog.query.filter_by(queue_id=lead_list.id)
        .order_by(AssignmentLog.assigned_at.desc())
        .paginate(page=page, per_page=20, error_out=False)
    )

    return render_template(
        "lead_lists/detail.html",
        lead_list=lead_list,
        logs=logs,
    )


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


@lead_lists_bp.route("/lead-lists/<lead_list_id>/edit", methods=["GET", "POST"])
@login_required
def edit_lead_list(lead_list_id: str):
    lead_list = _get_lead_list_or_404(lead_list_id)

    options, error = _load_close_options()

    if request.method == "POST":
        try:
            rules.update_lead_list(lead_list, _submitted_settings(options), options)
            return redirect(url_for("lead_lists.view_lead_list", lead_list_id=lead_list.id))
        except ValidationError as e:
            for msg in e.messages:
                flash(msg, "error")

    return render_template(
        "lead_lists/edit.html",
        lead_list=lead_list,
        rotations=list_groups(current_user.close_org_id),
        custom_fields=options.custom_fields,
        workflows=options.workflows,
        org_users=options.org_users,
        error=error,
    )


# ---------------------------------------------------------------------------
# Toggle pause / resume
# ---------------------------------------------------------------------------


@lead_lists_bp.route("/lead-lists/<lead_list_id>/toggle", methods=["POST"])
@login_required
def toggle_lead_list(lead_list_id: str):
    lead_list = _get_lead_list_or_404(lead_list_id)
    try:
        if lead_list.status == STATUS_PAUSED:
            rules.resume_lead_list(lead_list)
        elif lead_list.status == STATUS_ACTIVE:
            rules.pause_lead_list(lead_list)
        else:
            flash("This lead list cannot be toggled in its current state.", "error")
    except ValidationError as e:
        flash(str(e), "error")
    return redirect(url_for("lead_lists.view_lead_list", lead_list_id=lead_list.id))


# ---------------------------------------------------------------------------
# Manual check ("Check now")
# ---------------------------------------------------------------------------


@lead_lists_bp.route("/lead-lists/<lead_list_id>/check", methods=["POST"])
@login_required
def check_lead_list(lead_list_id: str):
    lead_list = _get_lead_list_or_404(lead_list_id)
    if lead_list.status != STATUS_ACTIVE:
        return jsonify({"error": "Lead list is not active."}), 400

    from ..services.assignment_engine import poll_queue

    try:
        result = poll_queue(lead_list.id)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if "error" in result:
        return jsonify(result), 500

    return jsonify(result)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


@lead_lists_bp.route("/lead-lists/<lead_list_id>/delete", methods=["POST"])
@login_required
def delete_lead_list(lead_list_id: str):
    lead_list = _get_lead_list_or_404(lead_list_id)
    rules.delete_lead_list(lead_list)
    return redirect(url_for("lead_lists.index"))
