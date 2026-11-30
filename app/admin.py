"""Admin area: four pages behind a sidebar (Overview, NGO verification, People, Donations)."""
from urllib.parse import urlparse

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from . import notifications
from .db import execute, query
from .main import platform_stats
from .security import login_required
from .storage import delete_file

bp = Blueprint("admin", __name__, url_prefix="/admin")

STATUS_LABELS = {"available": "Available", "requested": "Requested", "approved": "Approved",
                 "picked_up": "Picked up", "completed": "Completed", "expired": "Expired"}


def back(default):
    """After an action, return to the admin page the button was on."""
    ref = urlparse(request.referrer or "")
    if ref.path.startswith("/admin") and (not ref.netloc or ref.netloc == request.host):
        return redirect(ref.path + (f"?{ref.query}" if ref.query else ""))
    return redirect(url_for(default))


@bp.app_context_processor
def sidebar_counts():
    """Badges for the sidebar, only computed on admin pages."""
    if not (request.endpoint or "").startswith("admin.") or not g.get("user") or g.user["role"] != "admin":
        return {}
    return {"nav_counts": {
        "verify": query("SELECT COUNT(*) AS n FROM users WHERE role = 'ngo' AND is_verified = 0", one=True)["n"],
        "people": query("SELECT COUNT(*) AS n FROM users", one=True)["n"],
        "donations": query("SELECT COUNT(*) AS n FROM food_listings", one=True)["n"],
    }}


@bp.route("/")
@login_required("admin")
def dashboard():
    stats = platform_stats()
    stats["pending_ngos"] = query(
        "SELECT COUNT(*) AS n FROM users WHERE role = 'ngo' AND is_verified = 0", one=True)["n"]
    by_status = {s["status"]: s["n"] for s in query("SELECT status, COUNT(*) AS n FROM food_listings GROUP BY status")}
    top = query(
        "SELECT u.organization AS org, COUNT(*) AS donations, "
        "COALESCE(SUM(CASE WHEN f.status = 'completed' THEN f.quantity ELSE 0 END), 0) AS meals "
        "FROM food_listings f JOIN users u ON u.id = f.donor_id "
        "GROUP BY u.id, u.organization ORDER BY meals DESC, donations DESC LIMIT 5"
    )
    recent = query(
        "SELECT f.food_name, f.quantity, f.status, f.created_at, u.organization AS donor_org "
        "FROM food_listings f JOIN users u ON u.id = f.donor_id ORDER BY f.created_at DESC LIMIT 5"
    )
    return render_template("admin/dashboard.html", stats=stats, by_status=by_status, labels=STATUS_LABELS,
                           top=top, recent=recent, max_status=max(by_status.values() or [1]))


@bp.route("/verify")
@login_required("admin")
def verify_list():
    pending = query("SELECT * FROM users WHERE role = 'ngo' AND is_verified = 0 ORDER BY created_at")
    verified = query("SELECT * FROM users WHERE role = 'ngo' AND is_verified = 1 ORDER BY created_at DESC")
    return render_template("admin/verify.html", pending=pending, verified=verified)


@bp.route("/people")
@login_required("admin")
def people():
    users = query("SELECT * FROM users ORDER BY role, created_at DESC")
    tabs = {
        "all": lambda u: True,
        "donor": lambda u: u["role"] == "donor",
        "ngo": lambda u: u["role"] == "ngo",
        "off": lambda u: not u["active"],
    }
    tab = request.args.get("tab", "all")
    if tab not in tabs:
        tab = "all"
    counts = {k: sum(1 for u in users if f(u)) for k, f in tabs.items()}
    return render_template("admin/people.html", users=[u for u in users if tabs[tab](u)], tab=tab, counts=counts)


@bp.route("/donations")
@login_required("admin")
def donations():
    listings = query(
        "SELECT f.*, u.organization AS donor_org FROM food_listings f "
        "JOIN users u ON u.id = f.donor_id ORDER BY f.created_at DESC"
    )
    counts = {"all": len(listings)}
    for key in STATUS_LABELS:
        counts[key] = sum(1 for l in listings if l["status"] == key)
    tab = request.args.get("tab", "all")
    if tab not in counts:
        tab = "all"
    return render_template("admin/donations.html", labels=STATUS_LABELS, counts=counts, tab=tab,
                           listings=[l for l in listings if tab == "all" or l["status"] == tab])


@bp.route("/users/<int:user_id>/verify", methods=["POST"])
@login_required("admin")
def verify(user_id):
    _, changed = execute("UPDATE users SET is_verified = 1 WHERE id = ? AND role = 'ngo' AND is_verified = 0",
                         (user_id,))
    if changed:
        ngo = query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
        current_app.logger.info("event=ngo_verified user_id=%s admin_id=%s", user_id, g.user["id"])
        notifications.ngo_verified(ngo)  # SES email + SNS food-alert subscription
        flash(f"{ngo['organization']} is verified. They've been emailed and subscribed to food alerts.", "success")
    else:
        flash("This NGO is already verified, or wasn't found.", "warning")
    return back("admin.verify_list")


@bp.route("/users/<int:user_id>/toggle-active", methods=["POST"])
@login_required("admin")
def toggle_active(user_id):
    if user_id == g.user["id"]:
        flash("You can't deactivate your own account.", "warning")
        return back("admin.people")
    user = query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
    if not user:
        abort(404)
    execute("UPDATE users SET active = ? WHERE id = ?", (0 if user["active"] else 1, user_id))
    flash(f"{user['name']} {'deactivated' if user['active'] else 'reactivated'}.", "info")
    return back("admin.people")


@bp.route("/listings/<int:food_id>/remove", methods=["POST"])
@login_required("admin")
def remove_listing(food_id):
    listing = query("SELECT * FROM food_listings WHERE id = ?", (food_id,), one=True)
    if not listing:
        abort(404)
    execute("DELETE FROM food_listings WHERE id = ?", (food_id,))
    delete_file(listing["image_key"])
    flash("Donation removed.", "info")
    return back("admin.donations")
